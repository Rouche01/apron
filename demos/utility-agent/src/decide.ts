import {
  fillUtilityArgs,
  rankUtilityTools,
  utilityDescribeSchema,
  utilitySearchTools,
  type SeatDecider,
  type SeatDecision,
  type UtilityArgsFillResult,
  type UtilityFillBackend,
  type UtilityRankBackend,
  type UtilityToolRankResult,
} from "@useapron/seat";
import type { UtilityPlan } from "./plan.js";

const RANK_CONFIDENCE_FLOOR = 0.45;
const FILL_CONFIDENCE_FLOOR = 0.45;

export type DecideBackend = UtilityRankBackend;

/** Resolve demo backend: default `jev` (product path). `heuristic` for offline CI. */
export function resolveDecideBackend(
  raw = process.env.SEAT_DECIDE_BACKEND ?? process.env.SEAT_RANK_BACKEND
): DecideBackend {
  const v = (raw ?? "jev").trim().toLowerCase();
  if (v === "heuristic") return "heuristic";
  return "jev";
}

/** Scripted agent: search → rank → describe → fill → run → done. */
export function createUtilityAgentDecider(
  plan: UtilityPlan,
  backend: DecideBackend = resolveDecideBackend()
): SeatDecider {
  let ranked: UtilityToolRankResult | undefined;
  let filled: UtilityArgsFillResult | undefined;
  const rankBackend = backend as UtilityRankBackend;
  const fillBackend = backend as UtilityFillBackend;

  return {
    async decide({ goal, history }): Promise<SeatDecision> {
      const utils = history.filter((h) => h.decision.kind === "utility");
      const failed = history.find((h) => h.actionOk === false);
      if (failed) {
        return {
          kind: "need_human",
          reason: failed.actionError ?? "prior utility step failed",
        };
      }

      if (utils.length === 0) {
        return {
          kind: "utility",
          reason: `search for tools: ${plan.searchQuery}`,
          utility: { op: "search", query: plan.searchQuery },
        };
      }

      if (utils.length === 1) {
        const tools = utilitySearchTools(utils[0]?.utilityData);
        if (!tools.length) {
          return {
            kind: "need_human",
            reason: "utility.search returned no tools to rank",
          };
        }

        try {
          ranked = await rankUtilityTools({
            goal: goal.text,
            tools,
            backend: rankBackend,
          });
        } catch (err) {
          return {
            kind: "need_human",
            reason:
              err instanceof Error
                ? err.message
                : "rankUtilityTools failed",
          };
        }

        if (ranked.confidence < RANK_CONFIDENCE_FLOOR) {
          return {
            kind: "need_human",
            reason: `low rank confidence ${ranked.confidence.toFixed(2)} for ${ranked.tool} (floor ${RANK_CONFIDENCE_FLOOR})`,
          };
        }

        return {
          kind: "utility",
          reason: `describe ${ranked.tool} (rank=${ranked.backend} conf=${ranked.confidence.toFixed(2)})`,
          utility: { op: "describe", tool: ranked.tool },
        };
      }

      if (utils.length === 2) {
        const tool = ranked?.tool;
        if (!tool) {
          return {
            kind: "need_human",
            reason: "missing ranked tool before fill/run",
          };
        }

        const schema = utilityDescribeSchema(utils[1]?.utilityData);
        if (!schema?.properties) {
          return {
            kind: "need_human",
            reason: `describe for ${tool} missing input_schema`,
          };
        }

        try {
          filled = await fillUtilityArgs({
            goal: goal.text,
            tool,
            schema,
            backend: fillBackend,
          });
        } catch (err) {
          return {
            kind: "need_human",
            reason:
              err instanceof Error ? err.message : "fillUtilityArgs failed",
          };
        }

        if (filled.missing.length > 0) {
          return {
            kind: "need_human",
            reason: `fill missing required: ${filled.missing.join(", ")} (${filled.rationale ?? ""})`,
          };
        }
        if (filled.confidence < FILL_CONFIDENCE_FLOOR) {
          return {
            kind: "need_human",
            reason: `low fill confidence ${filled.confidence.toFixed(2)} (floor ${FILL_CONFIDENCE_FLOOR})`,
          };
        }

        return {
          kind: "utility",
          reason: `run ${tool} (${filled.backend}; ${filled.rationale ?? "filled"})`,
          utility: {
            op: "run",
            tool,
            args: filled.args,
          },
        };
      }

      return {
        kind: "done",
        reason:
          `completed ${plan.label} via search→rank→describe→fill→run` +
          (ranked ? ` (${ranked.tool})` : ""),
      };
    },
  };
}

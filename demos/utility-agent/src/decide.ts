import {
  rankUtilityTools,
  utilitySearchTools,
  type SeatDecider,
  type SeatDecision,
  type UtilityToolRankResult,
} from "@useapron/seat";
import type { UtilityPlan } from "./plan.js";

const RANK_CONFIDENCE_FLOOR = 0.45;

/** Scripted agent: search → rank → describe → run → done. */
export function createUtilityAgentDecider(plan: UtilityPlan): SeatDecider {
  let ranked: UtilityToolRankResult | undefined;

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
        const searchData = utils[0]?.utilityData;
        const tools = utilitySearchTools(searchData);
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
            backend: "heuristic",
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
          reason: `describe ${ranked.tool} (rank conf=${ranked.confidence.toFixed(2)})`,
          utility: { op: "describe", tool: ranked.tool },
        };
      }

      if (utils.length === 2) {
        const tool = ranked?.tool;
        if (!tool) {
          return {
            kind: "need_human",
            reason: "missing ranked tool before run",
          };
        }
        return {
          kind: "utility",
          reason: `run ${tool}`,
          utility: {
            op: "run",
            tool,
            ...(plan.argv ? { argv: plan.argv } : {}),
            ...(plan.args ? { args: plan.args } : {}),
          },
        };
      }

      return {
        kind: "done",
        reason: `completed ${plan.label} via search→rank→describe→run` +
          (ranked ? ` (${ranked.tool})` : ""),
      };
    },
  };
}

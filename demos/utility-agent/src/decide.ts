import type { SeatDecider, SeatDecision } from "@useapron/seat";
import type { UtilityPlan } from "./plan.js";

/** Scripted agent: search → describe → run (from plan) → done. */
export function createUtilityAgentDecider(plan: UtilityPlan): SeatDecider {
  return {
    async decide({ history }): Promise<SeatDecision> {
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
        return {
          kind: "utility",
          reason: `describe ${plan.tool}`,
          utility: { op: "describe", tool: plan.tool },
        };
      }
      if (utils.length === 2) {
        return {
          kind: "utility",
          reason: `run ${plan.tool}`,
          utility: {
            op: "run",
            tool: plan.tool,
            ...(plan.argv ? { argv: plan.argv } : {}),
            ...(plan.args ? { args: plan.args } : {}),
          },
        };
      }
      return {
        kind: "done",
        reason: `completed ${plan.label} via search→describe→run`,
      };
    },
  };
}

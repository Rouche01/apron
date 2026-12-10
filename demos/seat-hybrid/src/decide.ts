import type { SeatDecider, SeatDecision } from "@useapron/seat";

export const RESIZE_TOOL = "image-resize";
export const SEED_INPUT = "seeded.png";

/**
 * Scripted hybrid policy: after navigate bootstrap, search → describe → run → done.
 * Stand-in for a vision+tool LLM; swap for a live decider later if needed.
 */
export function createScriptedHybridDecider(args: {
  outputName: string;
  width: number;
}): SeatDecider {
  const { outputName, width } = args;
  return {
    async decide({ history }): Promise<SeatDecision> {
      const utils = history.filter((h) => h.decision.kind === "utility");
      const failed = history.find((h) => h.actionOk === false);
      if (failed) {
        return {
          kind: "need_human",
          reason: failed.actionError ?? "prior step failed",
        };
      }

      if (utils.length === 0) {
        return {
          kind: "utility",
          reason: "search Kimoyo tools for image resize",
          utility: { op: "search", query: "resize image" },
        };
      }
      if (utils.length === 1) {
        return {
          kind: "utility",
          reason: `describe ${RESIZE_TOOL}`,
          utility: { op: "describe", tool: RESIZE_TOOL },
        };
      }
      if (utils.length === 2) {
        return {
          kind: "utility",
          reason: `resize ${SEED_INPUT} → ${outputName} (width ${width})`,
          utility: {
            op: "run",
            tool: RESIZE_TOOL,
            args: {
              input: SEED_INPUT,
              width,
              output: outputName,
              overwrite: true,
            },
          },
        };
      }
      return {
        kind: "done",
        reason: `browser navigated + ${RESIZE_TOOL} wrote ${outputName}`,
      };
    },
  };
}

/**
 * Cheap structured planner: NL goal → search query + run args / expect.
 * Tool pick after search is rankUtilityTools in the decider (not keywords).
 */

export type UtilityExpect =
  | { kind: "kebab"; text: string }
  | { kind: "files"; name: string };

export interface UtilityPlan {
  label: string;
  searchQuery: string;
  /** Golden expected tool name (evidence assert); runtime pick uses rank. */
  expectedTool: string;
  argv?: string[];
  args?: Record<string, unknown>;
  expect: UtilityExpect;
}

const DEFAULT_KEBAB_INPUT = "Hello Apron Utility";
const DEFAULT_KEBAB_OUT = "hello-apron-utility";

/** Map a free-form goal to a deterministic utility plan. */
export function planFromGoal(goal: string): UtilityPlan {
  const g = goal.toLowerCase();

  if (
    g.includes("resize") ||
    g.includes("seeded.png") ||
    g.includes("image-resize")
  ) {
    const widthMatch = /width\s*[:=]?\s*(\d+)/i.exec(goal);
    const width = Math.max(1, Number(widthMatch?.[1] ?? "32") || 32);
    const outMatch =
      /(?:as|to|output)\s+([a-z0-9_.-]+\.png)/i.exec(goal) ||
      /\b(resized\.png)\b/i.exec(goal);
    const output = outMatch?.[1] ?? "resized.png";
    return {
      label: "image-resize",
      searchQuery: "resize image",
      expectedTool: "image-resize",
      args: {
        input: "seeded.png",
        width,
        output,
        overwrite: true,
      },
      expect: { kind: "files", name: output },
    };
  }

  // kebab / case-convert (default — no seed required)
  let input = DEFAULT_KEBAB_INPUT;
  const quoted =
    /:\s*(.+)$/.exec(goal.trim()) ||
    /["']([^"']+)["']/.exec(goal) ||
    /kebab-case[:\s]+(.+)$/i.exec(goal.trim());
  if (quoted?.[1]?.trim()) {
    input = quoted[1].trim();
  }
  const expectText = input
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");

  // Kimoyo ships canonical tool `case` (alias kebab-case); needs `to`.
  return {
    label: "kebab-case",
    searchQuery: "kebab-case",
    expectedTool: "case",
    args: {
      text: input,
      to: "kebab",
    },
    expect: {
      kind: "kebab",
      text: expectText || DEFAULT_KEBAB_OUT,
    },
  };
}

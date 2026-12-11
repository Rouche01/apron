/**
 * Cheap structured planner: NL goal → search query + expect.
 * Tool pick = rankUtilityTools; run args = fillUtilityArgs after describe.
 */

export type UtilityExpect =
  | { kind: "kebab"; text: string }
  | { kind: "files"; name: string };

export interface UtilityPlan {
  label: string;
  searchQuery: string;
  /** Golden expected canonical tool name (evidence assert). */
  expectedTool: string;
  expect: UtilityExpect;
}

const DEFAULT_KEBAB_INPUT = "Hello Apron Utility";
const DEFAULT_KEBAB_OUT = "hello-apron-utility";

/** Map a free-form goal to search query + evidence expect (no run args). */
export function planFromGoal(goal: string): UtilityPlan {
  const g = goal.toLowerCase();

  if (
    g.includes("resize") ||
    g.includes("seeded.png") ||
    g.includes("image-resize")
  ) {
    const outMatch =
      /(?:as|to|output)\s+([a-z0-9_.-]+\.png)/i.exec(goal) ||
      /\b(resized\.png)\b/i.exec(goal);
    const output = outMatch?.[1] ?? "resized.png";
    return {
      label: "image-resize",
      searchQuery: "image-resize",
      expectedTool: "image-resize",
      expect: { kind: "files", name: output },
    };
  }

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

  return {
    label: "kebab-case",
    searchQuery: "kebab-case",
    expectedTool: "case",
    expect: {
      kind: "kebab",
      text: expectText || DEFAULT_KEBAB_OUT,
    },
  };
}

/**
 * Cheap structured planner: NL goal → search query + expect.
 * Tool pick = rankUtilityTools; run args = fillUtilityArgs after describe.
 */

export type UtilityExpect =
  | { kind: "text"; text: string }
  | { kind: "files"; name: string };

export interface UtilityPlan {
  label: string;
  searchQuery: string;
  /** Golden expected canonical tool name (evidence assert). */
  expectedTool: string;
  expect: UtilityExpect;
}

const DEFAULT_CASE_INPUT = "Hello Apron Utility";

function extractCaseInput(goal: string): string {
  const quoted =
    /:\s*(.+)$/.exec(goal.trim()) ||
    /["']([^"']+)["']/.exec(goal) ||
    /(?:kebab|snake|camel)(?:-?case)?[:\s]+(.+)$/i.exec(goal.trim());
  if (quoted?.[1]?.trim()) return quoted[1].trim();
  return DEFAULT_CASE_INPUT;
}

function toKebab(input: string): string {
  return input
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

function toSnake(input: string): string {
  return input
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

function toCamel(input: string): string {
  const parts = input
    .trim()
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter(Boolean);
  if (!parts.length) return "";
  return (
    parts[0]! +
    parts
      .slice(1)
      .map((p) => p.charAt(0).toUpperCase() + p.slice(1))
      .join("")
  );
}

/** Map a free-form goal to search query + evidence expect (no run args). */
export function planFromGoal(goal: string): UtilityPlan {
  const g = goal.toLowerCase();

  if (
    g.includes("resize") ||
    g.includes("seeded.png") ||
    g.includes("image-resize") ||
    g.includes("video-resize") ||
    /\.(mp4|mov|webm|mkv)\b/i.test(goal)
  ) {
    const outMatch =
      /(?:as|to|output)\s+([a-z0-9_.-]+\.(?:png|mp4|mov))/i.exec(goal) ||
      /\b(resized\.(?:png|mp4))\b/i.exec(goal);
    const wantsVideo =
      /\b(mp4|mov|webm|mkv|video)\b/i.test(g) &&
      !/\b(png|jpe?g|gif|webp|image|photo|seeded)\b/i.test(g);
    const output =
      outMatch?.[1] ?? (wantsVideo ? "resized.mp4" : "resized.png");
    return {
      label: wantsVideo ? "video-resize" : "image-resize",
      searchQuery: wantsVideo ? "video-resize" : "image-resize",
      expectedTool: wantsVideo ? "video-resize" : "image-resize",
      expect: { kind: "files", name: output },
    };
  }

  const input = extractCaseInput(goal);

  // Note: snake_case is one \w-token in JS — allow [-_]? before "case"
  if (/\bsnake(?:[-_]?case)?\b/i.test(goal)) {
    return {
      label: "snake-case",
      searchQuery: "snake-case",
      expectedTool: "case",
      expect: { kind: "text", text: toSnake(input) || "hello_apron_utility" },
    };
  }

  if (/\bcamel(?:[-_]?case)?\b/i.test(goal)) {
    return {
      label: "camel-case",
      searchQuery: "camel-case",
      expectedTool: "case",
      expect: { kind: "text", text: toCamel(input) || "helloApronUtility" },
    };
  }

  return {
    label: "kebab-case",
    searchQuery: "kebab-case",
    expectedTool: "case",
    expect: {
      kind: "text",
      text: toKebab(input) || "hello-apron-utility",
    },
  };
}

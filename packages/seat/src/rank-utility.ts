/**
 * Host-side tool pick after Kimoyo `utility.search`.
 * Heuristic default (CI/offline); Jev backend lands in a follow-up.
 */

export type UtilityRankBackend = "heuristic" | "jev";

/** One candidate from search (or any host shortlist). */
export interface UtilityToolCandidate {
  name: string;
  summary?: string;
  aliases?: string[];
}

export interface RankUtilityToolsInput {
  goal: string;
  tools: UtilityToolCandidate[];
  /** Default `heuristic`. `jev` throws until that backend ships. */
  backend?: UtilityRankBackend;
}

export interface UtilityToolRankResult {
  tool: string;
  confidence: number;
  rationale?: string;
  backend: UtilityRankBackend;
}

const MIN_TOKEN_LEN = 2;

/**
 * Rank search hits for an NL goal. Does not call the gateway or Kimoyo.
 */
export async function rankUtilityTools(
  input: RankUtilityToolsInput
): Promise<UtilityToolRankResult> {
  const backend = input.backend ?? "heuristic";
  if (backend === "jev") {
    throw new Error(
      'rankUtilityTools: backend "jev" is not implemented yet; use "heuristic"'
    );
  }
  return rankHeuristic(input.goal, input.tools);
}

/**
 * Pull `{ name, summary?, aliases? }[]` from a utility search response body.
 * Accepts gateway/client shapes: `result.tools` or top-level `tools`.
 */
export function utilitySearchTools(data: unknown): UtilityToolCandidate[] {
  if (!data || typeof data !== "object") return [];
  const root = data as Record<string, unknown>;
  const nested =
    root.result && typeof root.result === "object" && !Array.isArray(root.result)
      ? (root.result as Record<string, unknown>)
      : undefined;
  const raw = nested?.tools ?? root.tools;
  if (!Array.isArray(raw)) return [];

  const out: UtilityToolCandidate[] = [];
  for (const item of raw) {
    if (typeof item === "string" && item.trim()) {
      out.push({ name: item.trim() });
      continue;
    }
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const rec = item as Record<string, unknown>;
    const name =
      typeof rec.name === "string"
        ? rec.name.trim()
        : typeof rec.id === "string"
          ? rec.id.trim()
          : "";
    if (!name) continue;
    const summary =
      typeof rec.summary === "string"
        ? rec.summary
        : typeof rec.description === "string"
          ? rec.description
          : undefined;
    const aliases = Array.isArray(rec.aliases)
      ? rec.aliases.filter((a): a is string => typeof a === "string" && a.trim() !== "")
      : undefined;
    out.push({ name, summary, aliases });
  }
  return out;
}

function rankHeuristic(
  goal: string,
  tools: UtilityToolCandidate[]
): UtilityToolRankResult {
  if (!tools.length) {
    throw new Error("rankUtilityTools: tools must not be empty");
  }

  const goalLower = goal.toLowerCase();
  const goalTokens = tokenize(goalLower);

  const scored = tools.map((tool, index) => ({
    tool,
    index,
    score: scoreTool(tool, goalLower, goalTokens),
  }));

  scored.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    return a.index - b.index; // preserve search order on ties
  });

  const best = scored[0]!;
  const second = scored[1];
  const confidence = confidenceFromScores(best.score, second?.score);

  return {
    tool: best.tool.name,
    confidence,
    rationale: `heuristic score=${best.score}` +
      (second ? ` (runner-up ${second.tool.name}=${second.score})` : ""),
    backend: "heuristic",
  };
}

function scoreTool(
  tool: UtilityToolCandidate,
  goalLower: string,
  goalTokens: string[]
): number {
  const name = tool.name.toLowerCase();
  const aliases = (tool.aliases ?? []).map((a) => a.toLowerCase());
  const summary = (tool.summary ?? "").toLowerCase();
  const nameParts = name.split(/[-_./\s]+/).filter((p) => p.length >= MIN_TOKEN_LEN);

  let score = 0;

  if (goalLower.includes(name)) {
    score += 8;
  }

  for (const alias of aliases) {
    if (alias && (goalLower.includes(alias) || alias.includes(goalLower.trim()))) {
      score += 5;
    }
  }

  for (const part of nameParts) {
    if (goalTokens.includes(part) || goalLower.includes(part)) {
      score += 3;
    }
  }

  const haystack = `${name} ${aliases.join(" ")} ${summary}`;
  for (const tok of goalTokens) {
    if (haystack.includes(tok)) {
      score += 1;
    }
  }

  // Soft domain priors (same spirit as demos/utility-agent plan.ts)
  if (
    /\b(kebab|case.?convert|snake|camel)\b/i.test(goalLower) &&
    /kebab|case|convert|slug/i.test(haystack)
  ) {
    score += 4;
  }
  if (
    /\b(resize|image|png|width)\b/i.test(goalLower) &&
    /resize|image|scale|png/i.test(haystack)
  ) {
    score += 4;
  }

  return score;
}

function confidenceFromScores(best: number, second?: number): number {
  if (best <= 0) {
    // No signal — still return first search hit, but low confidence
    return 0.25;
  }
  if (second == null) {
    return clamp01(0.55 + Math.min(best, 12) * 0.03);
  }
  if (second <= 0) {
    return clamp01(0.7 + Math.min(best, 10) * 0.025);
  }
  const margin = (best - second) / best;
  return clamp01(0.45 + margin * 0.45 + Math.min(best, 8) * 0.02);
}

function tokenize(text: string): string[] {
  return text
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter((t) => t.length >= MIN_TOKEN_LEN);
}

function clamp01(n: number): number {
  if (!Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(0, n));
}

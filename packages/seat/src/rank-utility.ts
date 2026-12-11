/**
 * Host-side tool pick after Kimoyo `utility.search`.
 * Inject a {@link UtilityToolRanker} (Jev built-in, BYO LLM, or degraded heuristic).
 */

import { jevDecide, type JevClientOptions } from "./jev.js";

/** One candidate from search (or any host shortlist). */
export interface UtilityToolCandidate {
  name: string;
  summary?: string;
  aliases?: string[];
}

export interface UtilityToolRankRequest {
  goal: string;
  tools: UtilityToolCandidate[];
  /** Max tools considered (search order). Default 20 for Jev shortlists. */
  maxCandidates?: number;
}

export interface UtilityToolRankResult {
  tool: string;
  confidence: number;
  rationale?: string;
  /** Ranker id (`jev`, `heuristic`, or host-chosen name). */
  backend: string;
}

/**
 * Pluggable tool picker. Apron does not embed a model — hosts inject Jev or BYO.
 */
export interface UtilityToolRanker {
  readonly name: string;
  rank(input: UtilityToolRankRequest): Promise<{
    tool: string;
    confidence: number;
    rationale?: string;
  }>;
}

export interface RankUtilityToolsInput extends UtilityToolRankRequest {
  /** Required: Jev factory, heuristic (degraded), or BYO. */
  ranker: UtilityToolRanker;
}

const JEV_RANK_MAX = 20;

const MIN_TOKEN_LEN = 2;

/** Skip when scoring summary overlap — too common in tool blurbs. */
const GOAL_STOPWORDS = new Set([
  "to",
  "as",
  "the",
  "a",
  "an",
  "for",
  "of",
  "and",
  "or",
  "with",
  "by",
  "from",
  "into",
  "on",
  "in",
  "at",
  "is",
  "this",
  "that",
  "make",
  "string",
]);

/**
 * Rank search hits for an NL goal via the injected ranker.
 * Does not call the gateway or Kimoyo.
 */
export async function rankUtilityTools(
  input: RankUtilityToolsInput
): Promise<UtilityToolRankResult> {
  if (!input.ranker) {
    throw new Error("rankUtilityTools: ranker is required");
  }
  if (!input.tools.length) {
    throw new Error("rankUtilityTools: tools must not be empty");
  }
  const out = await input.ranker.rank({
    goal: input.goal,
    tools: input.tools,
    maxCandidates: input.maxCandidates,
  });
  const known = input.tools.some((t) => t.name === out.tool);
  if (!known) {
    throw new Error(
      `rankUtilityTools: ranker "${input.ranker.name}" returned unknown tool ${JSON.stringify(out.tool)}`
    );
  }
  return {
    tool: out.tool,
    confidence: out.confidence,
    rationale: out.rationale,
    backend: input.ranker.name,
  };
}

/** Built-in TypeSafe Jev Choice ranker (`JEV_API_KEY` or options.apiKey). */
export function createJevUtilityRanker(
  options: JevClientOptions = {}
): UtilityToolRanker {
  return {
    name: "jev",
    async rank(input) {
      const cap = Math.max(1, input.maxCandidates ?? JEV_RANK_MAX);
      const shortlist = input.tools.slice(0, cap);
      if (!shortlist.length) {
        throw new Error("rankUtilityTools: tools must not be empty");
      }
      const criteria: Record<string, string | null> = {};
      for (const t of shortlist) {
        const bits = [
          t.summary?.trim(),
          t.aliases?.length ? `aliases: ${t.aliases.join(", ")}` : "",
        ].filter(Boolean);
        criteria[t.name] = bits.length ? bits.join(" | ") : null;
      }

      const decided = await jevDecide({
        ...options,
        state: {
          goal: input.goal,
          task: "Pick the single best Kimoyo utility tool for this goal.",
        },
        questions: {
          tool: {
            type: "choice",
            instructions:
              "Choose the one tool that best accomplishes the user's goal. " +
              "Prefer modality match (image vs video vs pdf). Prefer canonical " +
              "tool names whose aliases match the goal wording.",
            criteria,
          },
        },
      });

      const ans = decided.answers.tool!;
      return {
        tool: ans.choice,
        confidence: ans.confidence,
        rationale: decided.rationale,
      };
    },
  };
}

/**
 * Degraded keyword ranker for unit tests / air-gapped experiments.
 * Not a product default — prefer Jev or BYO LLM.
 */
export function createHeuristicUtilityRanker(): UtilityToolRanker {
  return {
    name: "heuristic",
    async rank(input) {
      const r = rankHeuristic(input.goal, input.tools);
      return {
        tool: r.tool,
        confidence: r.confidence,
        rationale: r.rationale,
      };
    },
  };
}

/**
 * @deprecated Use {@link createHeuristicUtilityRanker} — kept for existing tests.
 */
export function rankUtilityToolsHeuristic(
  goal: string,
  tools: UtilityToolCandidate[]
): UtilityToolRankResult {
  const r = rankHeuristic(goal, tools);
  return { ...r, backend: "heuristic" };
}

/** @deprecated Alias — use {@link UtilityToolRankResult}. */
export type UtilityToolHeuristicRankResult = UtilityToolRankResult;

/** @deprecated Rankers replace backend enums. */
export type UtilityRankBackend = string;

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
): {
  tool: string;
  confidence: number;
  rationale?: string;
  backend: "heuristic";
} {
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
    return a.index - b.index;
  });

  const best = scored[0]!;
  const second = scored[1];
  const confidence = confidenceFromScores(best.score, second?.score);

  return {
    tool: best.tool.name,
    confidence,
    rationale:
      `heuristic score=${best.score}` +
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
  const nameParts = name
    .split(/[-_./\s]+/)
    .filter((p) => p.length >= MIN_TOKEN_LEN);

  let score = 0;

  if (hasStandalonePhrase(goalLower, name)) {
    score += 12;
  }

  for (const alias of aliases) {
    if (alias && hasStandalonePhrase(goalLower, alias)) {
      score += 6;
    }
  }

  const matchedParts = nameParts.filter((p) => goalTokens.includes(p));
  score += matchedParts.length * 3;
  if (nameParts.length > 0) {
    score += (matchedParts.length / nameParts.length) * 6;
  }
  if (
    nameParts.length > 1 &&
    matchedParts.length === nameParts.length
  ) {
    score += nameParts.length * 2;
  }

  const haystack = `${name} ${aliases.join(" ")} ${summary}`;
  for (const tok of goalTokens) {
    if (GOAL_STOPWORDS.has(tok)) continue;
    if (haystack.includes(tok)) {
      score += 1;
    }
  }

  if (/\bkebab\b/i.test(goalLower) && /kebab|slug/i.test(haystack)) {
    score += 5;
  } else if (
    /\b(snake|camel|case.?convert)\b/i.test(goalLower) &&
    /snake|camel|case|convert|slug/i.test(haystack)
  ) {
    score += 3;
  }

  const wantsImage =
    /\b(png|jpe?g|gif|webp|image|photo|seeded)\b/i.test(goalLower);
  const wantsVideo =
    /\b(mp4|mov|webm|mkv|video|h\.?264)\b/i.test(goalLower);
  const toolIsVideo = /\bvideo\b/i.test(haystack) || name.startsWith("video-");
  const toolIsImage =
    /\b(image|png|jpe?g|photo)\b/i.test(haystack) ||
    name.startsWith("image-") ||
    name.includes("image");

  if (wantsImage && !wantsVideo) {
    if (toolIsImage) score += 6;
    if (toolIsVideo) score -= 8;
  } else if (wantsVideo && !wantsImage) {
    if (toolIsVideo) score += 6;
    if (toolIsImage) score -= 8;
  } else if (
    /\b(resize|width|height|scale)\b/i.test(goalLower) &&
    /resize|scale|width|height/i.test(haystack)
  ) {
    score += 3;
  }

  const compounds = goalLower.match(/\b[a-z0-9]+(?:-[a-z0-9]+)+\b/g) ?? [];
  for (const compound of compounds) {
    if (aliases.includes(compound)) {
      score += 8;
      continue;
    }
    if (
      compound !== name &&
      (compound.includes(name) || nameParts.every((p) => compound.includes(p))) &&
      nameParts.length < compound.split("-").length
    ) {
      score -= 10;
    }
  }

  return score;
}

function hasStandalonePhrase(hay: string, needle: string): boolean {
  if (!needle) return false;
  let from = 0;
  while (from <= hay.length) {
    const i = hay.indexOf(needle, from);
    if (i < 0) return false;
    const before = i === 0 ? "" : hay[i - 1]!;
    const afterIdx = i + needle.length;
    const after = afterIdx >= hay.length ? "" : hay[afterIdx]!;
    const beforeOk = !before || /[^a-z0-9-]/i.test(before);
    const afterOk = !after || /[^a-z0-9-]/i.test(after);
    const gluedBefore =
      before === "-" && i >= 2 && /[a-z0-9]/i.test(hay[i - 2]!);
    const gluedAfter =
      after === "-" && /[a-z0-9]/i.test(hay[afterIdx + 1] ?? "");
    if (beforeOk && afterOk && !gluedBefore && !gluedAfter) {
      return true;
    }
    from = i + 1;
  }
  return false;
}

function confidenceFromScores(best: number, second?: number): number {
  if (best <= 0) {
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

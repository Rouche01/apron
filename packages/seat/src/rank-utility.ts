/**
 * Host-side tool pick after Kimoyo `utility.search`.
 * Product path is **Jev only**. Heuristic remains as `rankUtilityToolsHeuristic`
 * for offline unit tests — not a supported product backend.
 */

import { jevDecide, type JevClientOptions } from "./jev.js";

export type UtilityRankBackend = "jev";

/** One candidate from search (or any host shortlist). */
export interface UtilityToolCandidate {
  name: string;
  summary?: string;
  aliases?: string[];
}

export interface RankUtilityToolsInput {
  goal: string;
  tools: UtilityToolCandidate[];
  /** Jev client options (`JEV_API_KEY` / overrides). */
  jev?: JevClientOptions;
  /** Max tools sent to Jev (search order). Default 20. */
  maxCandidates?: number;
}

export interface UtilityToolRankResult {
  tool: string;
  confidence: number;
  rationale?: string;
  backend: UtilityRankBackend;
}

/** Result of {@link rankUtilityToolsHeuristic} (tests only). */
export interface UtilityToolHeuristicRankResult {
  tool: string;
  confidence: number;
  rationale?: string;
  backend: "heuristic";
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
 * Rank search hits for an NL goal via Jev Choice.
 * Requires `JEV_API_KEY` (or `jev.apiKey`). Does not call the gateway/Kimoyo.
 */
export async function rankUtilityTools(
  input: RankUtilityToolsInput
): Promise<UtilityToolRankResult> {
  return rankJev(input);
}

/**
 * Offline keyword ranker for unit tests / fixtures. Not used by product hosts.
 */
export function rankUtilityToolsHeuristic(
  goal: string,
  tools: UtilityToolCandidate[]
): UtilityToolHeuristicRankResult {
  return rankHeuristic(goal, tools);
}

async function rankJev(
  input: RankUtilityToolsInput
): Promise<UtilityToolRankResult> {
  if (!input.tools.length) {
    throw new Error("rankUtilityTools: tools must not be empty");
  }
  const cap = Math.max(1, input.maxCandidates ?? JEV_RANK_MAX);
  const shortlist = input.tools.slice(0, cap);
  const criteria: Record<string, string | null> = {};
  for (const t of shortlist) {
    const bits = [
      t.summary?.trim(),
      t.aliases?.length ? `aliases: ${t.aliases.join(", ")}` : "",
    ].filter(Boolean);
    criteria[t.name] = bits.length ? bits.join(" | ") : null;
  }

  const decided = await jevDecide({
    ...input.jev,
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
  const known = shortlist.some((t) => t.name === ans.choice);
  if (!known) {
    throw new Error(
      `rankUtilityTools jev: choice "${ans.choice}" not in shortlist`
    );
  }

  return {
    tool: ans.choice,
    confidence: ans.confidence,
    rationale: decided.rationale,
    backend: "jev",
  };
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
): UtilityToolHeuristicRankResult {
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
  const nameParts = name
    .split(/[-_./\s]+/)
    .filter((p) => p.length >= MIN_TOKEN_LEN);

  let score = 0;

  // Full tool name as its own phrase — not a fragment inside "kebab-case"
  if (hasStandalonePhrase(goalLower, name)) {
    score += 12;
  }

  for (const alias of aliases) {
    if (alias && hasStandalonePhrase(goalLower, alias)) {
      score += 6;
    }
  }

  // Prefer tools whose *whole* name is explained by the goal (kebab-case > case)
  const matchedParts = nameParts.filter((p) => goalTokens.includes(p));
  score += matchedParts.length * 3;
  if (nameParts.length > 0) {
    score += (matchedParts.length / nameParts.length) * 6;
  }
  // Specificity: longer multi-segment names that fully match beat short generics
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

  // Soft domain priors — require the distinctive token on the tool side
  if (/\bkebab\b/i.test(goalLower) && /kebab|slug/i.test(haystack)) {
    score += 5;
  } else if (
    /\b(snake|camel|case.?convert)\b/i.test(goalLower) &&
    /snake|camel|case|convert|slug/i.test(haystack)
  ) {
    score += 3;
  }

  // Media modality: .png/.jpg → image tools; mp4/video → video tools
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

  // Penalize generic fragments when the goal names a longer compound
  // (e.g. bare tool "case" vs goal "...kebab-case...") — skip when an
  // alias is that compound (Kimoyo: name=case, aliases=["kebab-case"]).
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

/**
 * True when `needle` appears in `hay` as its own phrase, not glued into a
 * longer hyphenated/compound token (e.g. "case" inside "kebab-case").
 */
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
    // Reject mid-compound: letter-hyphen-needle or needle-hyphen-letter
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

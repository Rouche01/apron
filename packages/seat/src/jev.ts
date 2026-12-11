/**
 * Minimal TypeSafe Jev (SystemOne) HTTP client for seat rank/fill.
 * Pattern mirrored from relay `@relay/engines-decide` — no relay import.
 */

export const DEFAULT_JEV_BASE_URL = "https://api.typesafe.ai/v1/systemone";

export interface JevClientOptions {
  apiKey?: string;
  /** Full POST URL (default SystemOne). */
  baseUrl?: string;
  model?: string;
  fetchImpl?: typeof fetch;
}

export interface JevChoiceQuestion {
  type: "choice";
  instructions: string;
  /** candidate id → hint/label (null ok). */
  criteria: Record<string, string | null>;
}

export interface JevDecideInput extends JevClientOptions {
  state: string | Record<string, unknown>;
  questions: Record<string, JevChoiceQuestion>;
}

export interface JevChoiceResult {
  choice: string;
  confidence: number;
  probabilities?: Record<string, number>;
}

export interface JevDecideResult {
  answers: Record<string, JevChoiceResult>;
  model?: string;
  rationale: string;
}

interface JevResponseBody {
  model?: string;
  answers?: Record<
    string,
    {
      type?: string;
      choice?: string;
      confidence?: number;
      probabilities?: Record<string, number>;
    }
  >;
  error?: string | { message?: string };
}

function resolveOptions(options: JevClientOptions): {
  apiKey: string;
  baseUrl: string;
  model: string;
  fetchImpl: typeof fetch;
} {
  const apiKey = (options.apiKey ?? process.env.JEV_API_KEY ?? "").trim();
  if (!apiKey) {
    throw new Error("Jev requires JEV_API_KEY (or jev.apiKey)");
  }
  return {
    apiKey,
    baseUrl: (
      options.baseUrl ??
      process.env.JEV_BASE_URL ??
      DEFAULT_JEV_BASE_URL
    ).replace(/\/$/, ""),
    model: options.model ?? process.env.JEV_MODEL ?? "jev-latest",
    fetchImpl: options.fetchImpl ?? fetch,
  };
}

/**
 * POST one or more Choice questions to SystemOne.
 */
export async function jevDecide(
  input: JevDecideInput
): Promise<JevDecideResult> {
  const { apiKey, baseUrl, model, fetchImpl } = resolveOptions(input);
  const qids = Object.keys(input.questions);
  if (!qids.length) {
    throw new Error("jevDecide: questions must not be empty");
  }

  const questions: Record<
    string,
    { type: "choice"; instructions: string; criteria: Record<string, string | null> }
  > = {};
  for (const id of qids) {
    const q = input.questions[id]!;
    if (q.type !== "choice") {
      throw new Error(`jevDecide: unsupported question type for "${id}"`);
    }
    if (!Object.keys(q.criteria).length) {
      throw new Error(`jevDecide: choice "${id}" has no criteria`);
    }
    questions[id] = {
      type: "choice",
      instructions: q.instructions,
      criteria: q.criteria,
    };
  }

  const res = await fetchImpl(baseUrl, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${apiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model,
      state: input.state,
      questions,
    }),
  });

  const text = await res.text();
  let body: JevResponseBody;
  try {
    body = text ? (JSON.parse(text) as JevResponseBody) : {};
  } catch {
    throw new Error(
      `Jev returned non-JSON (${res.status}): ${text.slice(0, 200)}`
    );
  }

  if (!res.ok) {
    const errMsg =
      typeof body.error === "string"
        ? body.error
        : body.error?.message ?? text.slice(0, 200);
    throw new Error(`Jev HTTP ${res.status}: ${errMsg}`);
  }

  if (!body.answers) {
    throw new Error("Jev response missing answers");
  }

  const answers: Record<string, JevChoiceResult> = {};
  for (const id of qids) {
    const row = body.answers[id];
    if (!row || row.type !== "choice" || typeof row.choice !== "string") {
      throw new Error(`Jev response missing choice answer for "${id}"`);
    }
    answers[id] = {
      choice: row.choice,
      confidence: clamp01(
        typeof row.confidence === "number" ? row.confidence : 0.5
      ),
      probabilities: row.probabilities,
    };
  }

  return {
    answers,
    model: body.model ?? model,
    rationale: `jev:${body.model ?? model}`,
  };
}

function clamp01(n: number): number {
  if (!Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(0, n));
}

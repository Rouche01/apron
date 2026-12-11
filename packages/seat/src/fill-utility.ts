/**
 * Host-side utility arg fill: schema + goal → typed args before `utility run`.
 *
 * Callers inject a {@link UtilityArgsFiller}. Use {@link createJevUtilityArgsFiller}
 * (default for demos) or {@link createHeuristicUtilityArgsFiller} (degraded /
 * offline). BYO: implement the port against your LLM.
 */

import { jevDecide, type JevClientOptions } from "./jev.js";

export type UtilitySchemaProperty = {
  type?: string | string[];
  description?: string;
  enum?: unknown[];
  default?: unknown;
  [key: string]: unknown;
};

export type UtilityInputSchema = {
  type?: string;
  properties?: Record<string, UtilitySchemaProperty>;
  required?: string[];
  additionalProperties?: boolean;
};

export type UtilityArgsFillRequest = {
  goal: string;
  tool: string;
  schema: UtilityInputSchema;
  description?: string;
};

export type UtilityArgsFillResult = {
  /** Proposed args for `utility run`. */
  args: Record<string, unknown>;
  confidence: number;
  /** Required keys still missing after fill. */
  missing: string[];
  rationale: string;
  /** Filler id (`jev`, `heuristic`, or host-chosen name). */
  backend: string;
};

/** Pluggable fill backend — Jev factory, heuristic factory, or BYO LLM. */
export interface UtilityArgsFiller {
  readonly name: string;
  fill(input: UtilityArgsFillRequest): Promise<{
    args: Record<string, unknown>;
    confidence: number;
    missing: string[];
    rationale: string;
  }>;
}

export type FillUtilityArgsInput = UtilityArgsFillRequest & {
  /** Required: Jev factory, heuristic (degraded), or BYO. */
  filler: UtilityArgsFiller;
};

/**
 * Fill args via the injected filler. Does not call the gateway.
 * Callers fail closed on `missing` / low `confidence`.
 */
export async function fillUtilityArgs(
  input: FillUtilityArgsInput
): Promise<UtilityArgsFillResult> {
  if (!input.filler) {
    throw new Error("fillUtilityArgs: filler is required");
  }
  const props = input.schema.properties ?? {};
  if (!Object.keys(props).length) {
    return {
      args: {},
      confidence: 0,
      missing: input.schema.required ?? [],
      rationale: "describe returned no properties",
      backend: input.filler.name,
    };
  }

  const out = await input.filler.fill({
    goal: input.goal,
    tool: input.tool,
    schema: input.schema,
    description: input.description,
  });

  return {
    args: out.args,
    confidence: out.confidence,
    missing: out.missing,
    rationale: out.rationale,
    backend: input.filler.name,
  };
}

/**
 * Default fill path: SystemOne Choice over candidate values derived from the goal.
 */
export function createJevUtilityArgsFiller(
  options: JevClientOptions = {}
): UtilityArgsFiller {
  const minSlot = 0.45;
  return {
    name: "jev",
    async fill(input) {
      return fillWithJev(options, input, minSlot);
    },
  };
}

/**
 * Degraded / offline fill — regex + schema heuristics. Prefer Jev or BYO for
 * production quality.
 */
export function createHeuristicUtilityArgsFiller(): UtilityArgsFiller {
  return {
    name: "heuristic",
    async fill(input) {
      return fillHeuristic(input.goal, input.tool, input.schema);
    },
  };
}

/**
 * @deprecated Prefer {@link createHeuristicUtilityArgsFiller} + {@link fillUtilityArgs}.
 */
export function fillUtilityArgsHeuristic(
  goal: string,
  tool: string,
  schema: UtilityInputSchema
): UtilityArgsFillResult {
  return { ...fillHeuristic(goal, tool, schema), backend: "heuristic" };
}

/** @deprecated Fillers replace backend enums. */
export type UtilityFillBackend = string;

type JevChoiceQuestion = {
  type: "choice";
  instructions: string;
  criteria: Record<string, string | null>;
};

const OMIT = "__omit__";

async function fillWithJev(
  options: JevClientOptions,
  input: UtilityArgsFillRequest,
  minSlotConfidence: number
): Promise<{
  args: Record<string, unknown>;
  confidence: number;
  missing: string[];
  rationale: string;
}> {
  const props = input.schema.properties ?? {};
  const required = input.schema.required ?? [];
  const questions: Record<string, JevChoiceQuestion> = {};
  const codecs: Record<string, { decode: (choice: string) => unknown }> = {};

  for (const [key, prop] of Object.entries(props)) {
    const built = buildFieldChoice(input.goal, key, prop);
    if (!built) continue;
    questions[`arg_${key}`] = built.question;
    codecs[key] = { decode: built.decode };
  }

  if (!Object.keys(questions).length) {
    return {
      args: {},
      confidence: 0.2,
      missing: required.slice(),
      rationale: "jev fill: no candidate values extracted from goal",
    };
  }

  const decided = await jevDecide({
    ...options,
    state: {
      goal: input.goal,
      tool: input.tool,
      description: input.description ?? "",
      schema_keys: Object.keys(props).join(","),
      required: required.join(","),
    },
    questions,
  });

  const args: Record<string, unknown> = {};
  const confidences: number[] = [];
  const notes: string[] = [];

  for (const [key, codec] of Object.entries(codecs)) {
    const ans = decided.answers[`arg_${key}`];
    if (!ans) continue;
    if (ans.confidence < minSlotConfidence) {
      notes.push(`${key}=low_conf(${ans.confidence.toFixed(2)})`);
      continue;
    }
    confidences.push(ans.confidence);
    const value = codec.decode(ans.choice);
    if (value === undefined) {
      notes.push(`${key}=omit`);
      continue;
    }
    args[key] = value;
    notes.push(`${key}=${JSON.stringify(value)}`);
  }

  const missing = required.filter((k) => args[k] === undefined);
  const confidence = confidences.length
    ? Math.min(...confidences)
    : 0.25;

  return {
    args,
    confidence: missing.length ? Math.min(confidence, 0.4) : confidence,
    missing,
    rationale: `${decided.rationale}; ${notes.join(", ") || "no slots"}`,
  };
}

function buildFieldChoice(
  goal: string,
  key: string,
  prop: UtilitySchemaProperty
): {
  question: JevChoiceQuestion;
  decode: (choice: string) => unknown;
} | null {
  const desc = prop.description ?? key;
  const types = Array.isArray(prop.type)
    ? prop.type
    : prop.type
      ? [prop.type]
      : [];

  if (prop.enum && prop.enum.length) {
    const criteria: Record<string, string | null> = {};
    for (const v of prop.enum) {
      if (
        typeof v === "string" ||
        typeof v === "number" ||
        typeof v === "boolean"
      ) {
        criteria[String(v)] = String(v);
      }
    }
    if (!Object.keys(criteria).length) return null;
    criteria[OMIT] = "Leave this argument unset";
    return {
      question: {
        type: "choice",
        instructions: `Select the value for argument "${key}" (${desc}).`,
        criteria,
      },
      decode: (choice) => {
        if (choice === OMIT) return undefined;
        return prop.enum!.find((v) => String(v) === choice);
      },
    };
  }

  if (types.includes("boolean") || key === "overwrite" || key === "force") {
    return {
      question: {
        type: "choice",
        instructions: `Should argument "${key}" (${desc}) be true?`,
        criteria: {
          true: "Yes / enable",
          false: "No / disable",
          [OMIT]: "Leave unset",
        },
      },
      decode: (choice) => {
        if (choice === OMIT) return undefined;
        if (choice === "true") return true;
        if (choice === "false") return false;
        return undefined;
      },
    };
  }

  if (
    types.includes("number") ||
    types.includes("integer") ||
    key === "width" ||
    key === "height" ||
    key === "percent"
  ) {
    const nums = extractNumbers(goal);
    if (!nums.length) return null;
    const criteria: Record<string, string | null> = {};
    for (const n of nums) {
      criteria[String(n)] = String(n);
    }
    criteria[OMIT] = "Leave unset";
    return {
      question: {
        type: "choice",
        instructions: `Select the numeric value for "${key}" (${desc}).`,
        criteria,
      },
      decode: (choice) => {
        if (choice === OMIT) return undefined;
        const n = Number(choice);
        return Number.isFinite(n) ? n : undefined;
      },
    };
  }

  const candidates = extractStringCandidates(goal, key);
  if (!candidates.length) return null;
  const criteria: Record<string, string | null> = {};
  for (const c of candidates) {
    const id = `s_${hashId(c)}`;
    criteria[id] = c;
  }
  criteria[OMIT] = "Leave unset";
  const byId = new Map(
    Object.entries(criteria).filter(([id]) => id !== OMIT) as [string, string][]
  );
  return {
    question: {
      type: "choice",
      instructions: `Select the string value for "${key}" (${desc}).`,
      criteria,
    },
    decode: (choice) => {
      if (choice === OMIT) return undefined;
      return byId.get(choice);
    },
  };
}

function extractNumbers(goal: string): number[] {
  const out: number[] = [];
  const re = /\b(\d+)\b/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(goal))) {
    const n = Number(m[1]);
    if (Number.isFinite(n) && !out.includes(n)) out.push(n);
  }
  return out.slice(0, 8);
}

function extractStringCandidates(goal: string, key: string): string[] {
  const out: string[] = [];
  const add = (s: string | undefined) => {
    const t = s?.trim();
    if (t && !out.includes(t)) out.push(t);
  };

  const double = /"([^"]+)"/.exec(goal);
  add(double?.[1]);
  const single = /'([^']+)'/.exec(goal);
  add(single?.[1]);
  const afterColon = /:\s*(.+)$/.exec(goal.trim());
  if (afterColon?.[1] && !/^\d+$/.test(afterColon[1].trim())) {
    add(afterColon[1]);
  }
  const files = goal.match(
    /\b([a-z0-9_.-]+\.(?:png|jpe?g|gif|webp|pdf|txt|csv|mp4|mov))\b/gi
  );
  if (files) {
    for (const f of files) add(f);
  }
  if (/\bseeded\.png\b/i.test(goal)) add("seeded.png");
  if (key === "output" || key === "out") {
    const asMatch =
      /(?:as|to|output)\s+([a-z0-9_.-]+\.[a-z0-9]+)/i.exec(goal) ||
      /\b(resized\.png)\b/i.exec(goal);
    add(asMatch?.[1]);
  }

  return out.slice(0, 8);
}

function hashId(s: string): string {
  let h = 0;
  for (let i = 0; i < s.length; i++) {
    h = (h * 31 + s.charCodeAt(i)) | 0;
  }
  return `${(h >>> 0).toString(36)}_${s.length}`;
}

/**
 * Pull `input_schema` from a utility describe response body.
 */
export function utilityDescribeSchema(
  data: unknown
): UtilityInputSchema | undefined {
  if (!data || typeof data !== "object") return undefined;
  const root = data as Record<string, unknown>;
  const nested =
    root.result && typeof root.result === "object" && !Array.isArray(root.result)
      ? (root.result as Record<string, unknown>)
      : root;
  const schema = nested.input_schema ?? nested.inputSchema;
  if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
    return undefined;
  }
  const s = schema as Record<string, unknown>;
  const properties =
    s.properties && typeof s.properties === "object" && !Array.isArray(s.properties)
      ? (s.properties as Record<string, UtilitySchemaProperty>)
      : undefined;
  const required = Array.isArray(s.required)
    ? s.required.filter((x): x is string => typeof x === "string")
    : undefined;
  return {
    type: typeof s.type === "string" ? s.type : undefined,
    properties,
    required,
    additionalProperties:
      typeof s.additionalProperties === "boolean"
        ? s.additionalProperties
        : undefined,
  };
}

function fillHeuristic(
  goal: string,
  tool: string,
  schema: UtilityInputSchema
): Omit<UtilityArgsFillResult, "backend"> & { backend?: string } {
  const props = schema.properties ?? {};
  const required = schema.required ?? [];
  const args: Record<string, unknown> = {};
  const notes: string[] = [];

  for (const [key, prop] of Object.entries(props)) {
    const value = guessProperty(goal, tool, key, prop);
    if (value !== undefined) {
      args[key] = value;
      notes.push(`${key}=${JSON.stringify(value)}`);
    }
  }

  const missing = required.filter((k) => args[k] === undefined);
  const filledRequired = required.length - missing.length;
  const optionalFilled = Object.keys(args).length - filledRequired;

  let confidence: number;
  if (required.length === 0) {
    confidence = Object.keys(args).length ? 0.7 : 0.4;
  } else if (missing.length === 0) {
    confidence = clamp01(0.65 + Math.min(optionalFilled, 3) * 0.08);
  } else {
    confidence = clamp01(0.2 + (filledRequired / required.length) * 0.35);
  }

  return {
    args,
    confidence,
    missing,
    rationale:
      notes.length > 0
        ? `heuristic filled ${notes.join(", ")}` +
          (missing.length ? `; missing ${missing.join(",")}` : "")
        : missing.length
          ? `heuristic missing ${missing.join(",")}`
          : "heuristic no slots filled",
  };
}

function guessProperty(
  goal: string,
  tool: string,
  key: string,
  prop: UtilitySchemaProperty
): unknown {
  const k = key.toLowerCase();
  const goalTrim = goal.trim();

  if (k === "to" && Array.isArray(prop.enum)) {
    const picked = pickCaseTarget(goalTrim, prop.enum);
    if (picked !== undefined) return picked;
  }

  if (
    k === "text" ||
    k === "input_text" ||
    k === "string" ||
    k === "content"
  ) {
    const text = extractTextPayload(goalTrim);
    if (text) return text;
  }

  if (
    k === "input" ||
    k === "file" ||
    k === "path" ||
    k === "source" ||
    k === "image"
  ) {
    const file = extractFilename(goalTrim);
    if (file) return file;
    if (/\bseeded\.png\b/i.test(goalTrim)) return "seeded.png";
  }

  if (k === "output" || k === "out" || k === "destination") {
    const asMatch =
      /(?:as|to|output)\s+([a-z0-9_.-]+\.[a-z0-9]+)/i.exec(goalTrim) ||
      /\b(resized\.png)\b/i.exec(goalTrim);
    if (asMatch?.[1]) return asMatch[1];
  }

  if (k === "width" || k === "w") {
    const m = /width\s*[:=]?\s*(\d+)/i.exec(goalTrim);
    if (m) return Number(m[1]);
  }

  if (k === "height" || k === "h") {
    const m = /height\s*[:=]?\s*(\d+)/i.exec(goalTrim);
    if (m) return Number(m[1]);
  }

  if (k === "overwrite" || k === "force") {
    if (/\b(overwrite|force|replace)\b/i.test(goalTrim)) return true;
    if (tool.includes("resize") || /\bresize\b/i.test(goalTrim)) return true;
  }

  if (k === "percent") {
    const m = /(\d+)\s*%/.exec(goalTrim);
    if (m) return Number(m[1]);
  }

  return undefined;
}

function pickCaseTarget(
  goal: string,
  enumValues: unknown[]
): string | undefined {
  const allowed = enumValues.filter((v): v is string => typeof v === "string");
  const g = goal.toLowerCase();
  const hints: Array<[RegExp, string]> = [
    [/\bkebab(-?case)?\b/, "kebab"],
    [/\bsnake(-?case)?\b/, "snake"],
    [/\bcamel(-?case)?\b/, "camel"],
    [/\bpascal(-?case)?\b/, "pascal"],
    [/\bconstant(-?case)?\b/, "constant"],
    [/\btitle(-?case)?\b/, "title"],
    [/\blower(case)?\b/, "lower"],
    [/\bupper(case)?\b/, "upper"],
  ];
  for (const [re, target] of hints) {
    if (re.test(g) && allowed.includes(target)) return target;
  }
  return undefined;
}

function extractTextPayload(goal: string): string | undefined {
  const double = /"([^"]+)"/.exec(goal);
  if (double?.[1]?.trim()) return double[1].trim();
  const single = /'([^']+)'/.exec(goal);
  if (single?.[1]?.trim()) return single[1].trim();
  const afterColon = /:\s*(.+)$/.exec(goal.trim());
  if (afterColon?.[1]?.trim()) {
    const rest = afterColon[1].trim();
    if (!/^\d+$/.test(rest)) return rest;
  }
  return undefined;
}

function extractFilename(goal: string): string | undefined {
  return /\b([a-z0-9_.-]+\.(?:png|jpe?g|gif|webp|pdf|txt|csv))\b/i.exec(
    goal
  )?.[1];
}

function clamp01(n: number): number {
  if (!Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(0, n));
}

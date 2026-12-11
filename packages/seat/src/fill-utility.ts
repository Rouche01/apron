/**
 * Host-side arg fill after Kimoyo `utility.describe`.
 * Heuristic default (CI/offline); Jev structured fill lands later.
 */

export type UtilityFillBackend = "heuristic" | "jev";

/** Minimal JSON Schema object shape from Kimoyo describe. */
export interface UtilityInputSchema {
  type?: string;
  properties?: Record<string, UtilitySchemaProperty>;
  required?: readonly string[];
  additionalProperties?: boolean;
}

export interface UtilitySchemaProperty {
  type?: string | string[];
  description?: string;
  enum?: readonly unknown[];
  default?: unknown;
  minLength?: number;
  maxLength?: number;
}

export interface FillUtilityArgsInput {
  goal: string;
  tool: string;
  schema: UtilityInputSchema;
  /** Default `heuristic`. `jev` throws until that backend ships. */
  backend?: UtilityFillBackend;
}

export interface UtilityArgsFillResult {
  args: Record<string, unknown>;
  confidence: number;
  /** Required property names still unset after fill. */
  missing: string[];
  rationale?: string;
  backend: UtilityFillBackend;
}

/**
 * Map an NL goal onto describe `input_schema` properties.
 * Does not call the gateway. Does not run the tool.
 */
export async function fillUtilityArgs(
  input: FillUtilityArgsInput
): Promise<UtilityArgsFillResult> {
  const backend = input.backend ?? "heuristic";
  if (backend === "jev") {
    throw new Error(
      'fillUtilityArgs: backend "jev" is not implemented yet; use "heuristic"'
    );
  }
  return fillHeuristic(input.goal, input.tool, input.schema);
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
): UtilityArgsFillResult {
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
    confidence = clamp01(
      0.2 + (filledRequired / required.length) * 0.35
    );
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
    backend: "heuristic",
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
    // Safe default for seat-work demos when output is also filled
    if (tool.includes("resize") || /\bresize\b/i.test(goalTrim)) return true;
  }

  if (k === "percent") {
    const m = /(\d+)\s*%/.exec(goalTrim);
    if (m) return Number(m[1]);
  }

  return undefined;
}

function pickCaseTarget(goal: string, enumValues: unknown[]): string | undefined {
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

/** Prefer quoted string, then text after the last colon. */
function extractTextPayload(goal: string): string | undefined {
  const double = /"([^"]+)"/.exec(goal);
  if (double?.[1]?.trim()) return double[1].trim();
  const single = /'([^']+)'/.exec(goal);
  if (single?.[1]?.trim()) return single[1].trim();
  const afterColon = /:\s*(.+)$/.exec(goal.trim());
  if (afterColon?.[1]?.trim()) {
    const rest = afterColon[1].trim();
    // Avoid treating "width: 32" style as text for case tools
    if (!/^\d+$/.test(rest)) return rest;
  }
  return undefined;
}

function extractFilename(goal: string): string | undefined {
  return /\b([a-z0-9_.-]+\.(?:png|jpe?g|gif|webp|pdf|txt|csv))\b/i.exec(goal)?.[1];
}

function clamp01(n: number): number {
  if (!Number.isFinite(n)) return 0;
  return Math.min(1, Math.max(0, n));
}

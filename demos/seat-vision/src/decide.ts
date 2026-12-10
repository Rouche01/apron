import type { ComputerActionPayload } from "@useapron/client";
import type {
  SeatDecideInput,
  SeatDecision,
  SeatDecider,
} from "@useapron/seat";

const DESKTOP_ACTIONS = [
  "click",
  "double_click",
  "right_click",
  "move",
  "type",
  "key",
  "scroll",
] as const;

export type VisionProvider = "openai" | "anthropic";

export interface VisionDecideOptions {
  provider: VisionProvider;
  apiKey: string;
  model: string;
  /** OpenAI-compatible base (default api.openai.com). Ignored for anthropic. */
  baseUrl?: string;
}

function stripImage(b64: string): string {
  const m = /^data:image\/\w+;base64,(.+)$/s.exec(b64.trim());
  return m ? m[1]! : b64.trim();
}

function systemPrompt(goal: string): string {
  return [
    "You drive a remote Linux desktop (Firefox) via screenshot pixels.",
    "Coordinates are screenshot pixels: (0,0) top-left; x right; y down.",
    "Typical display ~1280×800.",
    `Goal: ${goal}`,
    "",
    "Reply with a single JSON object only (no markdown):",
    '{"kind":"act"|"done"|"need_human","reason":"string","action"?:{...}}',
    "",
    'kind "act" requires action with type one of:',
    DESKTOP_ACTIONS.join(", "),
    'Examples: {"type":"click","x":100,"y":200}, {"type":"type","text":"..."}, {"type":"key","text":"Return"}, {"type":"scroll","x":640,"y":400,"direction":"down","amount":3}',
    'Use kind "done" when the goal is clearly achieved.',
    'Use kind "need_human" for CAPTCHA / login walls you cannot pass.',
    "Do not invent utility/tool calls. Prefer one clear next action.",
  ].join("\n");
}

function parseDecision(raw: string): SeatDecision {
  let parsed: unknown;
  try {
    const cleaned = raw
      .trim()
      .replace(/^```(?:json)?\s*/i, "")
      .replace(/\s*```$/i, "");
    parsed = JSON.parse(cleaned);
  } catch {
    return {
      kind: "need_human",
      reason: `model returned non-JSON: ${raw.slice(0, 200)}`,
    };
  }
  if (!parsed || typeof parsed !== "object") {
    return { kind: "need_human", reason: "model JSON was not an object" };
  }
  const o = parsed as Record<string, unknown>;
  const kind = o.kind;
  if (kind !== "act" && kind !== "done" && kind !== "need_human") {
    return {
      kind: "need_human",
      reason: `invalid kind: ${String(kind)}`,
    };
  }
  const reason = typeof o.reason === "string" ? o.reason : undefined;
  if (kind === "done" || kind === "need_human") {
    return { kind, reason: reason ?? kind };
  }
  const action = o.action;
  if (!action || typeof action !== "object") {
    return { kind: "need_human", reason: 'kind "act" missing action object' };
  }
  const a = action as Record<string, unknown>;
  const type = typeof a.type === "string" ? a.type : "";
  if (!DESKTOP_ACTIONS.includes(type as (typeof DESKTOP_ACTIONS)[number])) {
    return {
      kind: "need_human",
      reason: `unsupported action type: ${type || "(empty)"}`,
    };
  }
  const payload: ComputerActionPayload = { type };
  for (const key of [
    "x",
    "y",
    "x1",
    "y1",
    "x2",
    "y2",
    "amount",
    "duration_ms",
  ] as const) {
    const v = a[key];
    if (typeof v === "number" && Number.isFinite(v)) {
      payload[key] = Math.round(v);
    }
  }
  if (typeof a.text === "string") payload.text = a.text;
  if (typeof a.direction === "string") payload.direction = a.direction;
  return { kind: "act", reason, action: payload };
}

async function decideOpenAI(
  opts: VisionDecideOptions,
  input: SeatDecideInput,
): Promise<SeatDecision> {
  const base = (opts.baseUrl ?? "https://api.openai.com/v1").replace(/\/$/, "");
  const img = stripImage(input.observation.imageBase64);
  const userText = [
    `Iteration ${input.iteration}/${input.maxIterations}.`,
    input.history.length
      ? `Recent decisions: ${input.history
          .slice(-4)
          .map((s) => `${s.decision.kind}:${s.decision.reason ?? ""}`)
          .join(" | ")}`
      : "No prior steps.",
    "What is the next decision?",
  ].join("\n");

  const res = await fetch(`${base}/chat/completions`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${opts.apiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: opts.model,
      temperature: 0.2,
      response_format: { type: "json_object" },
      messages: [
        { role: "system", content: systemPrompt(input.goal.text) },
        {
          role: "user",
          content: [
            { type: "text", text: userText },
            {
              type: "image_url",
              image_url: { url: `data:image/png;base64,${img}` },
            },
          ],
        },
      ],
    }),
  });
  if (!res.ok) {
    const body = await res.text();
    return {
      kind: "need_human",
      reason: `openai HTTP ${res.status}: ${body.slice(0, 300)}`,
    };
  }
  const data = (await res.json()) as {
    choices?: Array<{ message?: { content?: string } }>;
  };
  const content = data.choices?.[0]?.message?.content;
  if (!content) {
    return { kind: "need_human", reason: "openai empty content" };
  }
  return parseDecision(content);
}

async function decideAnthropic(
  opts: VisionDecideOptions,
  input: SeatDecideInput,
): Promise<SeatDecision> {
  const img = stripImage(input.observation.imageBase64);
  const userText = [
    `Iteration ${input.iteration}/${input.maxIterations}.`,
    input.history.length
      ? `Recent decisions: ${input.history
          .slice(-4)
          .map((s) => `${s.decision.kind}:${s.decision.reason ?? ""}`)
          .join(" | ")}`
      : "No prior steps.",
    "What is the next decision? JSON only.",
  ].join("\n");

  const res = await fetch("https://api.anthropic.com/v1/messages", {
    method: "POST",
    headers: {
      "x-api-key": opts.apiKey,
      "anthropic-version": "2023-06-01",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: opts.model,
      max_tokens: 1024,
      system: systemPrompt(input.goal.text),
      messages: [
        {
          role: "user",
          content: [
            {
              type: "image",
              source: { type: "base64", media_type: "image/png", data: img },
            },
            { type: "text", text: userText },
          ],
        },
      ],
    }),
  });
  if (!res.ok) {
    const body = await res.text();
    return {
      kind: "need_human",
      reason: `anthropic HTTP ${res.status}: ${body.slice(0, 300)}`,
    };
  }
  const data = (await res.json()) as {
    content?: Array<{ type?: string; text?: string }>;
  };
  const text = data.content?.find((c) => c.type === "text")?.text;
  if (!text) {
    return { kind: "need_human", reason: "anthropic empty text" };
  }
  return parseDecision(text);
}

/** Live vision decide (OpenAI-compatible or Anthropic). */
export function createVisionDecider(opts: VisionDecideOptions): SeatDecider {
  return {
    async decide(input) {
      if (opts.provider === "anthropic") {
        return decideAnthropic(opts, input);
      }
      return decideOpenAI(opts, input);
    },
  };
}

/** Offline stub for wiring tests without an API key. */
export function createStubDecider(): SeatDecider {
  return {
    async decide(input) {
      if (input.iteration >= Math.min(2, input.maxIterations)) {
        return {
          kind: "done",
          reason: "stub: assume goal met after bootstrap navigate",
        };
      }
      return {
        kind: "act",
        reason: "stub: no-op key to prove act path",
        action: { type: "key", text: "Escape" },
      };
    },
  };
}

export function resolveVisionOptionsFromEnv():
  | { mode: "stub" }
  | { mode: "live"; options: VisionDecideOptions } {
  if (process.env.SEAT_VISION_STUB === "1") {
    return { mode: "stub" };
  }
  const openaiKey = process.env.OPENAI_API_KEY?.trim();
  if (openaiKey) {
    return {
      mode: "live",
      options: {
        provider: "openai",
        apiKey: openaiKey,
        model: process.env.OPENAI_MODEL?.trim() || "gpt-4o",
        baseUrl: process.env.OPENAI_BASE_URL?.trim(),
      },
    };
  }
  const anthropicKey = process.env.ANTHROPIC_API_KEY?.trim();
  if (anthropicKey) {
    return {
      mode: "live",
      options: {
        provider: "anthropic",
        apiKey: anthropicKey,
        model:
          process.env.ANTHROPIC_MODEL?.trim() || "claude-sonnet-4-20250514",
      },
    };
  }
  throw new Error(
    "Set OPENAI_API_KEY or ANTHROPIC_API_KEY, or SEAT_VISION_STUB=1 (see .env.example)",
  );
}

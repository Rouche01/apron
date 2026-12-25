/**
 * Phone computer tools: `computer_observe`, `computer_long_press`,
 * `computer_swipe`, `computer_launch`.
 *
 * Thin wrappers over `StickySession`, matching the action payloads the phone
 * worker accepts (`phone/app.py`) and the names/fields in
 * `schemas/openai-tools.json`. Every tool requires an active lease; gateway
 * failures map through `mapClientError`, local preconditions return `toolError`.
 * stdout stays JSON-RPC, nothing here logs.
 */
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import type { ComputerActionPayload } from "@useapron/client";
import { z } from "zod";
import { mapClientError, toolError } from "../errors.js";
import type { StickySession } from "../session.js";

export const PHONE_TOOL_NAMES = [
  "computer_observe",
  "computer_long_press",
  "computer_swipe",
  "computer_launch",
] as const;

type PhoneToolResult = CallToolResult;

function jsonResult(payload: unknown): CallToolResult {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function noActiveLeaseError(tool: string): PhoneToolResult {
  return toolError(`${tool}: no active lease; call apron_lease first.`);
}

function coordinateSchema(axis: "x" | "y" | "x1" | "y1" | "x2" | "y2") {
  const horizontal = axis === "x" || axis === "x1" || axis === "x2";
  const start = axis.endsWith("1");
  const end = axis.endsWith("2");
  const label = start ? "Swipe start" : end ? "Swipe end" : "";
  const prefix = label ? `${label} ` : "";
  return z
    .number()
    .int()
    .min(0)
    .describe(
      `${prefix}${horizontal ? "horizontal pixel from the left" : "vertical pixel from the top"} of the screenshot.`
    );
}

const durationSchema = z
  .number()
  .int()
  .min(1)
  .max(10000)
  .optional()
  .describe("Gesture duration in milliseconds, 1..10000 (worker default when omitted).");

async function runPhoneAction(
  tool: string,
  session: StickySession,
  payload: ComputerActionPayload
): Promise<PhoneToolResult> {
  if (!session.hasActiveLease()) return noActiveLeaseError(tool);
  const result = await session.action(payload);
  if (!result.success) return mapClientError(result, { tool });
  return jsonResult(result.data ?? { ok: true });
}

export function registerPhoneTools(
  server: McpServer,
  session: StickySession
): void {
  server.registerTool(
    "computer_observe",
    {
      title: "Observe the active phone seat",
      description:
        "Phone only: screenshot plus trimmed UIAutomator tree. Returns an image content block and a text block with JSON ({elements, geometry, element_count, …}, without the base64 image). Desktop seats return a clear phone-only error — use computer_screenshot instead. Optional max_elements caps the tree (1..500, worker default 200).",
      inputSchema: {
        max_elements: z
          .number()
          .int()
          .min(1)
          .max(500)
          .optional()
          .describe("Maximum UIAutomator elements to return (1..500, default 200)."),
      },
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ max_elements }): Promise<PhoneToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("computer_observe");
      }
      const result = await session.observe(max_elements);
      if (!result.success) {
        return mapClientError(result, { tool: "computer_observe" });
      }
      const data = result.data ?? {};
      const image = typeof data.image === "string" ? data.image : "";
      if (!image) {
        return toolError(
          "computer_observe: gateway response contained no image data."
        );
      }
      const tree: Record<string, unknown> = { ...data };
      delete tree.image;
      return {
        content: [
          { type: "image", data: image, mimeType: "image/png" },
          { type: "text", text: JSON.stringify(tree) },
        ],
      };
    }
  );

  server.registerTool(
    "computer_long_press",
    {
      title: "Long-press a phone coordinate",
      description:
        "Phone: long-press at (x, y). Optional duration_ms (1..10000; worker default ~800).",
      inputSchema: {
        x: coordinateSchema("x"),
        y: coordinateSchema("y"),
        duration_ms: durationSchema.describe(
          "Long-press duration in milliseconds, 1..10000 (worker default ~800)."
        ),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x, y, duration_ms }): Promise<PhoneToolResult> => {
      const payload: ComputerActionPayload = { type: "long_press", x, y };
      if (duration_ms !== undefined) payload.duration_ms = duration_ms;
      return runPhoneAction("computer_long_press", session, payload);
    }
  );

  server.registerTool(
    "computer_swipe",
    {
      title: "Swipe on the phone seat",
      description:
        "Phone: swipe from (x1, y1) to (x2, y2). Optional duration_ms (1..10000; worker default ~300).",
      inputSchema: {
        x1: coordinateSchema("x1"),
        y1: coordinateSchema("y1"),
        x2: coordinateSchema("x2"),
        y2: coordinateSchema("y2"),
        duration_ms: durationSchema.describe(
          "Swipe duration in milliseconds, 1..10000 (worker default ~300)."
        ),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x1, y1, x2, y2, duration_ms }): Promise<PhoneToolResult> => {
      const payload: ComputerActionPayload = {
        type: "swipe",
        x1,
        y1,
        x2,
        y2,
      };
      if (duration_ms !== undefined) payload.duration_ms = duration_ms;
      return runPhoneAction("computer_swipe", session, payload);
    }
  );

  server.registerTool(
    "computer_launch",
    {
      title: "Launch a phone app or uri",
      description:
        "Phone: launch an app by package name and/or open a VIEW uri (deep link / https). Provide package, uri, or both.",
      inputSchema: {
        package: z
          .string()
          .min(1)
          .optional()
          .describe("Android package name, e.g. com.example.app."),
        uri: z
          .string()
          .min(1)
          .optional()
          .describe("Optional VIEW uri / deep link (https or intent)."),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ package: pkg, uri }): Promise<PhoneToolResult> => {
      if (!pkg && !uri) {
        return toolError("computer_launch: provide package and/or uri.");
      }
      const payload: ComputerActionPayload = { type: "launch" };
      if (pkg !== undefined) payload.package = pkg;
      if (uri !== undefined) payload.uri = uri;
      return runPhoneAction("computer_launch", session, payload);
    }
  );
}

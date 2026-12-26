/**
 * Desktop computer tools: `computer_screenshot`, `computer_click`,
 * `computer_double_click`, `computer_right_click`, `computer_move`,
 * `computer_type`, `computer_key`, `computer_scroll`, `computer_utility`.
 *
 * Thin wrappers over `StickySession`, matching the names/fields in
 * `schemas/openai-tools.json`. Every tool requires an active lease; gateway
 * failures map through `mapClientError`, local preconditions return
 * `toolError`. stdout stays JSON-RPC, nothing here logs.
 */
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import type { ComputerActionPayload } from "@useapron/client";
import { z } from "zod";
import { mapClientError, toolError } from "../errors.js";
import type { StickySession } from "../session.js";

export const COMPUTER_TOOL_NAMES = [
  "computer_screenshot",
  "computer_click",
  "computer_double_click",
  "computer_right_click",
  "computer_move",
  "computer_type",
  "computer_key",
  "computer_scroll",
  "computer_open_url",
  "computer_utility",
] as const;

type ComputerToolResult = CallToolResult;
type ActionPayload = ComputerActionPayload & { settle_ms?: number };

function settleSchema() {
  return z
    .number()
    .int()
    .min(0)
    .max(5000)
    .optional()
    .describe(
      "Optional wait after the action in ms (max 5000) so the GUI settles before the next screenshot."
    );
}

function jsonResult(payload: unknown): CallToolResult {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function noActiveLeaseError(tool: string): ComputerToolResult {
  return toolError(`${tool}: no active lease; call apron_lease first.`);
}

function coordinateSchema(axis: "x" | "y") {
  return z
    .number()
    .int()
    .min(0)
    .describe(
      axis === "x"
        ? "Horizontal pixel in the last screenshot (origin top-left, 0..screenshot_width-1; 1:1 with the screenshot image)."
        : "Vertical pixel in the last screenshot (origin top-left, 0..screenshot_height-1; 1:1 with the screenshot image)."
    );
}

async function runAction(
  tool: string,
  session: StickySession,
  payload: ActionPayload
): Promise<ComputerToolResult> {
  if (!session.hasActiveLease()) return noActiveLeaseError(tool);
  const result = await session.action(payload);
  if (!result.success) return mapClientError(result, { tool });
  return jsonResult(result.data ?? { ok: true });
}

export function registerComputerTools(
  server: McpServer,
  session: StickySession
): void {
  server.registerTool(
    "computer_screenshot",
    {
      title: "Screenshot the active seat",
      description:
        "Capture the active lease's screen as a PNG image content block plus a short text block with session info (session_id, kind, seat_id, expires_at, workspace_id/workspace_status, screenshot_width/screenshot_height, display_width/display_height). Optional max_width or scale downscales the image; click/type coordinates are always in the returned screenshot's pixel space (the worker maps them back to display pixels). Request screenshots sparingly — they are token-heavy.",
      inputSchema: {
        max_width: z.number().int().min(1).max(8192).optional().describe("Downscale the screenshot to at most this width in pixels (opt-in)."),
        scale: z.number().min(0.05).max(1).optional().describe("Downscale factor 0.05..1 (e.g. 0.5 = half size)."),
      },
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ max_width, scale }): Promise<ComputerToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("computer_screenshot");
      }
      const result = await session.screenshot({ maxWidth: max_width, scale });
      if (!result.success) {
        return mapClientError(result, { tool: "computer_screenshot" });
      }
      const image =
        typeof result.data?.image === "string" ? result.data.image : "";
      if (!image) {
        return toolError(
          "computer_screenshot: gateway response contained no image data."
        );
      }
      const status = session.getStatus();
      const width =
        typeof result.data?.width === "number" ? result.data.width : null;
      const height =
        typeof result.data?.height === "number" ? result.data.height : null;
      const info = {
        session_id: status.session_id,
        kind: status.kind,
        seat_id: status.seat_id,
        expires_at: status.expires_at,
        workspace_id: status.workspace_id,
        workspace_status: status.workspace_status,
        ...(width !== null && height !== null
          ? { screenshot_width: width, screenshot_height: height }
          : {}),
        ...(typeof result.data?.display_width === "number" &&
        typeof result.data?.display_height === "number"
          ? {
              display_width: result.data.display_width,
              display_height: result.data.display_height,
            }
          : {}),
      };
      return {
        content: [
          { type: "image", data: image, mimeType: "image/png" },
          { type: "text", text: JSON.stringify(info) },
        ],
      };
    }
  );

  server.registerTool(
    "computer_click",
    {
      title: "Click a desktop coordinate",
      description:
        "Move to (x, y) and left-click (phone: tap). x/y are pixels in the last computer_screenshot (origin top-left, 1:1 with its reported screenshot_width/screenshot_height).",
      inputSchema: {
        x: coordinateSchema("x"),
        y: coordinateSchema("y"),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x, y, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_click", session, { type: "click", x, y, settle_ms })
  );

  server.registerTool(
    "computer_double_click",
    {
      title: "Double-click a desktop coordinate",
      description: "Move to (x, y) and double left-click; x/y are screenshot pixels (origin top-left).",
      inputSchema: {
        x: coordinateSchema("x"),
        y: coordinateSchema("y"),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x, y, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_double_click", session, {
        type: "double_click",
        x,
        y,
        settle_ms,
      })
  );

  server.registerTool(
    "computer_right_click",
    {
      title: "Right-click a desktop coordinate",
      description: "Move to (x, y) and right-click; x/y are screenshot pixels (origin top-left).",
      inputSchema: {
        x: coordinateSchema("x"),
        y: coordinateSchema("y"),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x, y, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_right_click", session, {
        type: "right_click",
        x,
        y,
        settle_ms,
      })
  );

  server.registerTool(
    "computer_move",
    {
      title: "Move the mouse pointer",
      description: "Move the mouse pointer to (x, y) without clicking; x/y are screenshot pixels (origin top-left).",
      inputSchema: {
        x: coordinateSchema("x"),
        y: coordinateSchema("y"),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ x, y, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_move", session, { type: "move", x, y, settle_ms })
  );

  server.registerTool(
    "computer_type",
    {
      title: "Type text into the focused window",
      description:
        "Type text into the focused window (Unicode string). Does not press Enter — follow with computer_key { key: 'Return' } (or pass settle_ms on either call).",
      inputSchema: {
        text: z.string().min(1).describe("Text to type."),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ text, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_type", session, { type: "type", text, settle_ms })
  );

  server.registerTool(
    "computer_key",
    {
      title: "Press a key or chord",
      description:
        "Desktop: xdotool key/chord (e.g. Return, ctrl+l; common aliases accepted: enter, esc, tab, space, backspace, delete, up/down/left/right, home/end, pageup/pagedown). Phone: Android key name (back, home, recents, enter, delete, escape) or numeric keycode. The gateway action payload carries the key in `text`.",
      inputSchema: {
        key: z
          .string()
          .min(1)
          .describe("The `key` parameter (not `text`) holds the key name or chord, e.g. Return, enter, ctrl+l; aliases are normalized by the worker."),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ key, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_key", session, { type: "key", text: key, settle_ms })
  );

  server.registerTool(
    "computer_scroll",
    {
      title: "Scroll the active seat",
      description:
        "Desktop: scroll wheel repeats. Phone: vertical swipe near mid-screen (or x, y). direction up|down; amount scales distance (default 3).",
      inputSchema: {
        direction: z
          .enum(["up", "down"])
          .default("down")
          .describe("Scroll direction (default down)."),
        amount: z
          .number()
          .int()
          .min(1)
          .max(50)
          .default(3)
          .describe("Wheel repeats / swipe scale, 1..50 (default 3)."),
        x: coordinateSchema("x").optional(),
        y: coordinateSchema("y").optional(),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ direction, amount, x, y, settle_ms }): Promise<ComputerToolResult> => {
      const payload: ActionPayload = {
        type: "scroll",
        direction,
        amount,
        settle_ms,
      };
      if (x !== undefined) payload.x = x;
      if (y !== undefined) payload.y = y;
      return runAction("computer_scroll", session, payload);
    }
  );

  server.registerTool(
    "computer_open_url",
    {
      title: "Open a URL in the focused browser",
      description:
        "Desktop: focus the address bar, type the URL, press Return, and optionally wait settle_ms (default 0; max 5000) for the page to load. One call instead of key → type → key.",
      inputSchema: {
        url: z.string().trim().min(1).describe("URL to open (e.g. https://news.ycombinator.com)."),
        settle_ms: settleSchema(),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ url, settle_ms }): Promise<ComputerToolResult> =>
      runAction("computer_open_url", session, {
        type: "open_url",
        text: url,
        settle_ms,
      })
  );

  server.registerTool(
    "computer_utility",
    {
      title: "Run a desktop seat utility (Kimoyo)",
      description:
        "Desktop only: Kimoyo toolbox on the leased seat (search / describe / run under SEAT_WORK_DIR). Requires UTILITY_TOOLS=1 on the worker; phone seats return a clear error. Prefer search then describe before run when the tool name is unknown. Only search/describe are read-only; run executes a tool.",
      inputSchema: {
        op: z
          .enum(["search", "describe", "run"])
          .describe(
            "search: find tools by query; describe: schema for one tool; run: execute a tool"
          ),
        query: z
          .string()
          .optional()
          .describe("Required for op=search — natural-language tool search."),
        tool: z
          .string()
          .regex(/^[a-z0-9]+(?:-[a-z0-9]+)*$/)
          .optional()
          .describe("Kebab-case tool id for op=describe or op=run."),
        argv: z
          .array(z.string())
          .optional()
          .describe("Positional CLI args for op=run (alternative to args)."),
        args: z
          .record(z.string(), z.unknown())
          .optional()
          .describe(
            "Named args for op=run (mapped to kimoyo flags; paths relative to SEAT_WORK_DIR)."
          ),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ op, query, tool, argv, args }): Promise<ComputerToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("computer_utility");
      }
      if (session.getKind() === "phone") {
        return toolError(
          "computer_utility: desktop-only — phone seats have no Kimoyo toolbox."
        );
      }
      const result = await session.utility({
        op,
        ...(query !== undefined ? { query } : {}),
        ...(tool !== undefined ? { tool } : {}),
        ...(argv !== undefined ? { argv } : {}),
        ...(args !== undefined ? { args } : {}),
      });
      if (!result.success) {
        return mapClientError(result, { tool: "computer_utility" });
      }
      return jsonResult(result.data ?? {});
    }
  );
}

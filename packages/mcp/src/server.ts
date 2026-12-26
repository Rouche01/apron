/**
 * Minimal Apron MCP server: protocol declaration + tool registry.
 *
 * Registers `apron_version`, the lifecycle tools (`apron_lease`,
 * `apron_heartbeat`, `apron_park`, `apron_acquire`, `apron_recycle`,
 * `apron_reset`, `apron_status`), the desktop computer tools (`computer_screenshot`,
 * click/double/right/move, type/key/scroll, `computer_utility`), the phone
 * tools (`computer_observe`, `computer_long_press`, `computer_swipe`,
 * `computer_launch`), and the workspace tools (create/list/get/fork/export/
 * import, `apron_wait_workspace`).
 *
 * Uses the SDK's high-level `McpServer` + `registerTool` (the low-level
 * `Server` class is deprecated for normal tool registration).
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import {
  createStickySessionFromEnv,
  type StickySession,
} from "./session.js";
import { registerComputerTools } from "./tools/computer.js";
import { registerLifecycleTools } from "./tools/lifecycle.js";
import { registerPhoneTools } from "./tools/phone.js";
import { registerWorkspaceTools } from "./tools/workspace.js";

export const SERVER_NAME = "@useapron/mcp";
export const SERVER_VERSION = "0.4.0";

export const VERSION_TOOL_NAME = "apron_version";

export interface ApronServerOptions {
  gatewayUrl?: string | null;
  /** Sticky session shared with signal handlers; defaults to one from env. */
  session?: StickySession;
}

export function createApronServer(options: ApronServerOptions = {}): McpServer {
  const session =
    options.session ??
    createStickySessionFromEnv(
      options.gatewayUrl !== undefined
        ? { gatewayUrl: options.gatewayUrl ?? "" }
        : {}
    );
  const gatewayUrl =
    options.gatewayUrl !== undefined
      ? options.gatewayUrl
      : session.getGatewayUrl() ||
        (process.env.COMPUTER_GATEWAY_URL ?? null);

  const server = new McpServer(
    { name: SERVER_NAME, version: SERVER_VERSION },
    {
      instructions:
        "Apron seat automation over the gateway in COMPUTER_GATEWAY_URL. Golden recipe: apron_workspace_create → apron_lease { workspace_id, workspace_auto_export: true } (waits bounded for the import; call apron_wait_workspace if workspace_status is still importing) → desktop computer tools (computer_screenshot, computer_click, computer_type, computer_key, computer_scroll, computer_utility, …) or phone tools (computer_observe, computer_long_press, computer_swipe, computer_launch; lease kind=phone) → apron_recycle when done. Seats are sticky per host process (job_id defaults to a random per-process id; pass a stable job_id or APRON_JOB_ID to resume across restarts). Releasing: apron_park means 'pause, might continue' — soft release, seat stays warm and still holds a seat slot until PARKED_TTL_SEC, and apron_acquire resumes it; apron_recycle means 'done' — wipes state and frees the seat now. Use park while the user is still with you or you are unsure; use recycle when the user signals completion ('that's all', 'we're done', 'close it') or the task is finished with no follow-up expected. When in doubt, park and ask. Announce every release in one line (park vs recycle and what it means), and never recycle silently with unsaved work — export the workspace first. Phone seats are recycled automatically on exit. apron_heartbeat, apron_reset, and apron_status manage the seat; apron_workspace_create/list/get/fork/export/import move durable workspaces.",
    }
  );

  server.registerTool(
    VERSION_TOOL_NAME,
    {
      description:
        "Report the @useapron/mcp server version and configured gateway URL. Makes no network call.",
      inputSchema: {},
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
    },
    () => {
      const payload = {
        name: SERVER_NAME,
        version: SERVER_VERSION,
        gateway_url: gatewayUrl,
      };
      return {
        content: [{ type: "text", text: JSON.stringify(payload) }],
      };
    }
  );

  registerLifecycleTools(server, session);
  registerComputerTools(server, session);
  registerPhoneTools(server, session);
  registerWorkspaceTools(server, session);

  return server;
}

/**
 * Minimal Apron MCP server: protocol declaration + tool registry.
 *
 * Registers `apron_version`, the lifecycle tools (`apron_lease`,
 * `apron_heartbeat`, `apron_park`, `apron_acquire`, `apron_recycle`,
 * `apron_status`), and the desktop computer tools (`computer_screenshot`,
 * click/double/right/move, type/key/scroll, `computer_utility`); phone
 * observe/action and workspace tools land in later phases.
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

export const SERVER_NAME = "@useapron/mcp";
export const SERVER_VERSION = "0.1.0";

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
        "Apron seat automation over the gateway in COMPUTER_GATEWAY_URL. Call apron_lease to claim a sticky seat, then desktop computer tools (computer_screenshot, computer_click, computer_type, computer_key, computer_scroll, computer_utility, …); apron_heartbeat, apron_park, apron_acquire, apron_recycle, and apron_status manage it. Phone observe/action tools and workspace tools are coming.",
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

  return server;
}

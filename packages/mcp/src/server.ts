/**
 * Minimal Apron MCP server: protocol declaration + tool registry.
 *
 * Only `apron_version` is registered while the package is a scaffold; lease /
 * observe / act / workspace tools land in later phases.
 *
 * Uses the SDK's high-level `McpServer` + `registerTool` (the low-level
 * `Server` class is deprecated for normal tool registration).
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";

export const SERVER_NAME = "@useapron/mcp";
export const SERVER_VERSION = "0.1.0";

export const VERSION_TOOL_NAME = "apron_version";

export interface ApronServerOptions {
  gatewayUrl?: string | null;
}

export function createApronServer(options: ApronServerOptions = {}): McpServer {
  const gatewayUrl =
    options.gatewayUrl !== undefined
      ? options.gatewayUrl
      : (process.env.COMPUTER_GATEWAY_URL ?? null);

  const server = new McpServer(
    { name: SERVER_NAME, version: SERVER_VERSION },
    {
      instructions:
        "Apron seat automation over the gateway in COMPUTER_GATEWAY_URL. Lease, observe, act, and workspace tools are coming; only apron_version is available in this scaffold.",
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

  return server;
}

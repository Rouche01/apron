/**
 * One Apron MCP process per agent: spawns `@useapron/mcp` as a child process
 * over stdio and talks to the gateway exclusively through `tools/list` and
 * `tools/call` (the same surface pi exposes to its model).
 */
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

/** Call timeout for one MCP tool call (lease + workspace wait can exceed the SDK 60s default). */
export const CALL_TIMEOUT_MS = 120_000;

const STDERR_TAIL_LIMIT = 15;

export class DemoError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "DemoError";
  }
}

/** A tool call the MCP server answered with `isError: true`. */
export class ToolCallError extends DemoError {
  constructor(message: string) {
    super(message);
    this.name = "ToolCallError";
  }
}

export type ToolContentBlock =
  | { type: "text"; text: string }
  | { type: "image"; data: string; mimeType?: string }
  | { type: string; [key: string]: unknown };

export interface ToolResult {
  isError?: boolean;
  content: ToolContentBlock[];
}

export interface McpAgentOptions {
  /** Label used in logs and on the MCP client handshake. */
  name: string;
  /** Absolute path to the built `@useapron/mcp` entry (`packages/mcp/dist/index.js`). */
  serverEntry: string;
  gatewayUrl: string;
  token: string;
  /** Per-agent `APRON_STATE_DIR` so each process starts with clean sticky state. */
  stateDir: string;
}

export class McpAgent {
  readonly name: string;
  private readonly options: McpAgentOptions;
  private readonly client: Client;
  private readonly transport: StdioClientTransport;
  private readonly stderrTail: string[] = [];
  private connected = false;

  constructor(options: McpAgentOptions) {
    this.options = options;
    this.name = options.name;
    this.transport = new StdioClientTransport({
      command: process.execPath,
      args: [options.serverEntry],
      env: {
        COMPUTER_GATEWAY_URL: options.gatewayUrl,
        COMPUTER_API_TOKEN: options.token,
        APRON_STATE_DIR: options.stateDir,
        PATH: process.env.PATH ?? "",
        HOME: process.env.HOME ?? "",
      },
      stderr: "pipe",
    });
    this.transport.stderr?.on("data", (chunk: Buffer | string) => {
      for (const line of String(chunk).split("\n")) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        this.stderrTail.push(trimmed);
        if (this.stderrTail.length > STDERR_TAIL_LIMIT) this.stderrTail.shift();
      }
    });
    this.client = new Client(
      { name: `apron-demo-${options.name}`, version: "0.0.0" },
      { capabilities: {} }
    );
  }

  /** Connect (MCP initialize) and return the tool names from `tools/list`. */
  async connect(): Promise<string[]> {
    await this.client.connect(this.transport);
    this.connected = true;
    const { tools } = await this.client.listTools();
    return tools.map((tool) => tool.name);
  }

  /** True once the MCP handshake completed (a connected agent may hold a lease). */
  isConnected(): boolean {
    return this.connected;
  }

  /** Call one MCP tool; throws `ToolCallError` when the server flags `isError`. */
  async call(
    name: string,
    args: Record<string, unknown> = {}
  ): Promise<ToolResult> {
    const result = (await this.client.callTool(
      { name, arguments: args },
      undefined,
      { timeout: CALL_TIMEOUT_MS }
    )) as unknown as ToolResult;
    if (result.isError) {
      const text = textOf(result) || "(no error text)";
      // The Apron MCP server already prefixes its errors with the tool name.
      throw new ToolCallError(
        text.startsWith(name)
          ? `${this.name}: ${text}`
          : `${this.name}: ${name} failed: ${text}`
      );
    }
    return result;
  }

  /** Last stderr lines from the MCP server process (for failure diagnostics). */
  stderrTailText(): string {
    return this.stderrTail.join("\n");
  }

  async close(): Promise<void> {
    if (!this.connected) {
      await this.transport.close().catch(() => undefined);
      return;
    }
    this.connected = false;
    await this.client.close().catch(() => undefined);
  }
}

/** Concatenate every text content block of a tool result. */
export function textOf(result: ToolResult): string {
  return result.content
    .filter((block): block is { type: "text"; text: string } => block.type === "text")
    .map((block) => block.text)
    .join("\n");
}

/** Parse the JSON text block the Apron MCP server returns for structured tools. */
export function parseJson<T>(result: ToolResult, label: string): T {
  const text = textOf(result);
  if (!text) throw new DemoError(`${label}: tool result had no text content block`);
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new DemoError(`${label}: tool result was not JSON: ${text.slice(0, 200)}`);
  }
}

/** First image content block, or null when the result carries no image. */
export function firstImage(
  result: ToolResult
): { data: string; mimeType: string } | null {
  for (const block of result.content) {
    if (block.type !== "image") continue;
    const data = typeof block.data === "string" ? block.data : "";
    const mimeType = typeof block.mimeType === "string" ? block.mimeType : "";
    if (data) return { data, mimeType };
  }
  return null;
}

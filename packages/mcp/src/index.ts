#!/usr/bin/env node
/**
 * `@useapron/mcp` — stdio MCP server entry point.
 *
 * stdout is reserved for JSON-RPC; logs go to stderr only.
 */
import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { createApronServer } from "./server.js";

export async function main(): Promise<void> {
  const server = createApronServer();
  const transport = new StdioServerTransport();
  await server.connect(transport);
  console.error(
    `[apron-mcp] stdio server ready (gateway: ${
      process.env.COMPUTER_GATEWAY_URL ?? "unset"
    })`
  );
}

function isDirectRun(): boolean {
  const entry = process.argv[1];
  if (!entry) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(entry)).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  main().catch((error: unknown) => {
    console.error(
      "[apron-mcp] fatal:",
      error instanceof Error ? error.message : error
    );
    process.exitCode = 1;
  });
}

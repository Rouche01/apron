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
import {
  MAX_PARK_ON_EXIT_TIMEOUT_MS,
  StickySession,
  createStickySessionFromEnv,
} from "./session.js";

/**
 * Park any active lease (bounded ≤ 2s) on SIGTERM/SIGINT, then exit.
 * A second signal follows the default terminate behavior because listeners are
 * registered with `once`.
 */
export function installSignalHandlers(session: StickySession): void {
  const shutdown = (signal: NodeJS.Signals): void => {
    console.error(
      `[apron-mcp] ${signal} received; parking active lease (max ${MAX_PARK_ON_EXIT_TIMEOUT_MS}ms)`
    );
    void session
      .parkOnExit(MAX_PARK_ON_EXIT_TIMEOUT_MS)
      .catch((error: unknown) => {
        console.error(
          "[apron-mcp] park-on-exit error:",
          error instanceof Error ? error.message : error
        );
      })
      .finally(() => {
        process.exit(0);
      });
  };
  process.once("SIGTERM", () => shutdown("SIGTERM"));
  process.once("SIGINT", () => shutdown("SIGINT"));
}

export async function main(): Promise<void> {
  const session = createStickySessionFromEnv();
  const server = createApronServer({ session });
  const transport = new StdioServerTransport();
  await server.connect(transport);
  installSignalHandlers(session);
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

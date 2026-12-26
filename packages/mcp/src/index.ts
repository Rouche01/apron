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
 * Apply the exit policy (`APRON_ON_EXIT`, bounded ≤ 2s) on signals AND on
 * stdin EOF / transport close — a normal MCP host shutdown closes stdin, so
 * signals alone leak the seat until the gateway TTL expires.
 */
function createShutdown(session: StickySession): (reason: string) => void {
  let shuttingDown = false;
  return (reason: string): void => {
    if (shuttingDown) return;
    shuttingDown = true;
    console.error(
      `[apron-mcp] ${reason}; applying exit policy (max ${MAX_PARK_ON_EXIT_TIMEOUT_MS}ms)`
    );
    void session
      .releaseOnExit(MAX_PARK_ON_EXIT_TIMEOUT_MS)
      .then((result) => {
        if (result.action === "none") {
          console.error("[apron-mcp] exit policy none; seat left as-is");
        } else if (result.released) {
          console.error(
            `[apron-mcp] ${result.action} completed on exit for session ${session.getLastLeaseInfo()?.session_id ?? ""}`
          );
        } else if (result.error) {
          console.error(
            `[apron-mcp] ${result.action}-on-exit failed: ${result.error}`
          );
        }
      })
      .catch((error: unknown) => {
        console.error(
          "[apron-mcp] release-on-exit error:",
          error instanceof Error ? error.message : error
        );
      })
      .finally(() => {
        process.exit(0);
      });
  };
}

export function installSignalHandlers(session: StickySession): void {
  const shutdown = createShutdown(session);
  process.once("SIGTERM", () => shutdown("SIGTERM"));
  process.once("SIGINT", () => shutdown("SIGINT"));
  process.stdin.once("end", () => shutdown("stdin EOF"));
  process.stdin.once("close", () => shutdown("stdin closed"));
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

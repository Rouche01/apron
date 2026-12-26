import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import {
  SERVER_NAME,
  SERVER_VERSION,
  VERSION_TOOL_NAME,
  createApronServer,
} from "../src/server.js";
import { COMPUTER_TOOL_NAMES } from "../src/tools/computer.js";
import { LIFECYCLE_TOOL_NAMES } from "../src/tools/lifecycle.js";
import { PHONE_TOOL_NAMES } from "../src/tools/phone.js";
import { WORKSPACE_TOOL_NAMES } from "../src/tools/workspace.js";

async function connectPair(): Promise<{
  client: Client;
  close: () => Promise<void>;
}> {
  const server = createApronServer({ gatewayUrl: "http://gateway.test:9000" });
  const client = new Client({ name: "test-host", version: "0.0.0" });
  const [clientTransport, serverTransport] =
    InMemoryTransport.createLinkedPair();
  await server.connect(serverTransport);
  await client.connect(clientTransport);
  return {
    client,
    close: async () => {
      await client.close();
      await server.close();
    },
  };
}

describe("apron MCP server scaffold", () => {
  it("declares the package name and version from package.json", () => {
    const pkg = JSON.parse(
      readFileSync(new URL("../../package.json", import.meta.url), "utf8")
    ) as { name: string; version: string };
    assert.equal(SERVER_NAME, pkg.name);
    assert.equal(SERVER_VERSION, pkg.version);
  });

  it("completes the initialize handshake and lists apron_version plus the lifecycle, desktop computer, phone, and workspace tools", async () => {
    const { client, close } = await connectPair();
    try {
      assert.deepEqual(client.getServerVersion(), {
        name: SERVER_NAME,
        version: SERVER_VERSION,
      });
      const { tools } = await client.listTools();
      assert.deepEqual(
        tools.map((tool) => tool.name),
        [
          VERSION_TOOL_NAME,
          ...LIFECYCLE_TOOL_NAMES,
          ...COMPUTER_TOOL_NAMES,
          ...PHONE_TOOL_NAMES,
          ...WORKSPACE_TOOL_NAMES,
        ]
      );
      const byName = new Map(tools.map((tool) => [tool.name, tool]));
      const version = byName.get(VERSION_TOOL_NAME);
      assert.equal(version?.annotations?.readOnlyHint, true);
      assert.equal(version?.annotations?.destructiveHint, false);
      const status = byName.get("apron_status");
      assert.equal(status?.annotations?.readOnlyHint, true);
      const recycle = byName.get("apron_recycle");
      assert.equal(recycle?.annotations?.destructiveHint, true);
      const reset = byName.get("apron_reset");
      assert.equal(reset?.annotations?.readOnlyHint, false);
      assert.equal(reset?.annotations?.destructiveHint, true);
      const screenshot = byName.get("computer_screenshot");
      assert.equal(screenshot?.annotations?.readOnlyHint, true);
      assert.equal(screenshot?.annotations?.destructiveHint, false);
      const click = byName.get("computer_click");
      assert.equal(click?.annotations?.readOnlyHint, false);
      assert.equal(click?.annotations?.destructiveHint, true);
      const utility = byName.get("computer_utility");
      assert.equal(utility?.annotations?.readOnlyHint, false);
      const observe = byName.get("computer_observe");
      assert.equal(observe?.annotations?.readOnlyHint, true);
      assert.equal(observe?.annotations?.destructiveHint, false);
      for (const name of [
        "computer_long_press",
        "computer_swipe",
        "computer_launch",
      ]) {
        const action = byName.get(name);
        assert.equal(action?.annotations?.readOnlyHint, false);
        assert.equal(action?.annotations?.destructiveHint, true);
      }
      const workspaceList = byName.get("apron_workspace_list");
      assert.equal(workspaceList?.annotations?.readOnlyHint, true);
      assert.equal(workspaceList?.annotations?.destructiveHint, false);
      const workspaceGet = byName.get("apron_workspace_get");
      assert.equal(workspaceGet?.annotations?.readOnlyHint, true);
      const workspaceExport = byName.get("apron_workspace_export");
      assert.equal(workspaceExport?.annotations?.readOnlyHint, false);
      assert.equal(workspaceExport?.annotations?.destructiveHint, false);
    } finally {
      await close();
    }
  });

  it("returns version and gateway URL from apron_version", async () => {
    const { client, close } = await connectPair();
    try {
      const result = await client.callTool({
        name: VERSION_TOOL_NAME,
        arguments: {},
      });
      assert.notEqual(result.isError, true);
      const { content } = result as CallToolResult;
      const block = content[0];
      assert.equal(block?.type, "text");
      if (block?.type !== "text") throw new Error("expected text content");
      assert.deepEqual(JSON.parse(block.text), {
        name: SERVER_NAME,
        version: SERVER_VERSION,
        gateway_url: "http://gateway.test:9000",
      });
    } finally {
      await close();
    }
  });

  it("reports unknown tools as tool errors", async () => {
    const { client, close } = await connectPair();
    try {
      const result = await client.callTool({
        name: "apron_not_a_tool",
        arguments: {},
      });
      assert.equal(result.isError, true);
      const { content } = result as CallToolResult;
      const block = content[0];
      assert.equal(block?.type, "text");
      if (block?.type !== "text") throw new Error("expected text content");
      assert.match(block.text, /not found/i);
    } finally {
      await close();
    }
  });
});

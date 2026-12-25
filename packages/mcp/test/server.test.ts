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

  it("completes the initialize handshake and lists only the apron_version placeholder tool", async () => {
    const { client, close } = await connectPair();
    try {
      assert.deepEqual(client.getServerVersion(), {
        name: SERVER_NAME,
        version: SERVER_VERSION,
      });
      const { tools } = await client.listTools();
      assert.deepEqual(
        tools.map((tool) => tool.name),
        [VERSION_TOOL_NAME]
      );
      const annotations = tools[0]?.annotations;
      assert.equal(annotations?.readOnlyHint, true);
      assert.equal(annotations?.destructiveHint, false);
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
        name: "apron_lease",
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

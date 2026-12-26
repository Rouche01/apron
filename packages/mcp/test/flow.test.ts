import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, it } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import { createApronServer } from "../src/server.js";
import { StickySession } from "../src/session.js";

const TINY_PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAF/gL+X4k9WQAAAABJRU5ErkJggg==";

type RouteHandler = (req: {
  method: string;
  path: string;
  search: string;
  body: unknown;
  headers: Headers;
}) => { status: number; json?: unknown; headers?: Record<string, string> };

function mockGateway(handlers: Record<string, RouteHandler>): typeof fetch {
  return async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    const method = (init?.method ?? "GET").toUpperCase();
    const key = `${method} ${url.pathname}`;
    const handler = handlers[key];
    if (!handler) {
      return new Response(JSON.stringify({ detail: `no route ${key}` }), {
        status: 404,
        headers: { "Content-Type": "application/json" },
      });
    }
    let body: unknown;
    if (init?.body) {
      body = JSON.parse(String(init.body));
    }
    const result = handler({
      method,
      path: url.pathname,
      search: url.search,
      body,
      headers: new Headers(init?.headers),
    });
    return new Response(
      result.json !== undefined ? JSON.stringify(result.json) : null,
      {
        status: result.status,
        headers: {
          "Content-Type": "application/json",
          ...(result.headers ?? {}),
        },
      }
    );
  };
}

function leaseJson(
  sessionId: string,
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return {
    session_id: sessionId,
    api_base: `http://gw/v1/sessions/${sessionId}`,
    vnc_url: "http://localhost:6081/vnc.html",
    expires_at: "2099-01-01T00:00:00Z",
    kind: "desktop",
    seat_id: "desk1",
    agent_id: "agent-1",
    job_id: "agent-1",
    recording: false,
    workspace_id: null,
    workspace_status: "none",
    seat_work_max_bytes: 268435456,
    ...overrides,
  };
}

async function connectServer(session: StickySession): Promise<{
  client: Client;
  close: () => Promise<void>;
}> {
  const server = createApronServer({ session });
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

async function callJson(
  client: Client,
  name: string,
  args: Record<string, unknown> = {}
): Promise<Record<string, unknown>> {
  const result = (await client.callTool({
    name,
    arguments: args,
  })) as CallToolResult;
  assert.notEqual(
    result.isError,
    true,
    `expected ${name} to succeed: ${JSON.stringify(result.content)}`
  );
  const block = result.content[0];
  assert.equal(block?.type, "text");
  if (block?.type !== "text") throw new Error("expected text content");
  return JSON.parse(block.text) as Record<string, unknown>;
}

describe("mocked end-to-end MCP tool flow", () => {
  const tempDirs: string[] = [];
  const sessions: StickySession[] = [];

  afterEach(() => {
    for (const session of sessions.splice(0)) {
      session.stopHeartbeat();
    }
    for (const dir of tempDirs.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("walks lease → screenshot → click → park → acquire with workspace reattach through MCP tool calls", async () => {
    const stateDir = mkdtempSync(join(tmpdir(), "apron-mcp-flow-"));
    tempDirs.push(stateDir);
    const leaseBodies: Array<Record<string, unknown>> = [];
    const actionBodies: Array<Record<string, unknown>> = [];
    const acquireBodies: Array<Record<string, unknown>> = [];
    const parkCalls: string[] = [];

    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        leaseBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: "importing",
          }),
        };
      },
      "POST /v1/sessions/sess-1/heartbeat": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "ready",
        }),
      }),
      "GET /v1/sessions/sess-1/screenshot": () => ({
        status: 200,
        json: { image: TINY_PNG_BASE64 },
      }),
      "POST /v1/sessions/sess-1/action": ({ body }) => {
        actionBodies.push(body as Record<string, unknown>);
        return { status: 200, json: { ok: true } };
      },
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        parkCalls.push(search);
        return {
          status: 200,
          json: {
            ok: true,
            parked: true,
            session_id: "sess-1",
            vnc_url: "http://localhost:6081/vnc.html",
          },
        };
      },
      "POST /v1/sessions/sess-1/acquire": ({ body }) => {
        acquireBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: "ready",
          }),
        };
      },
    });

    const session = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    sessions.push(session);
    const { client, close } = await connectServer(session);
    try {
      const leased = await callJson(client, "apron_lease", {
        workspace_id: "ws-1",
        workspace_auto_export: true,
      });
      assert.equal(leaseBodies.length, 1);
      assert.equal(leaseBodies[0]?.workspace_id, "ws-1");
      assert.equal(leaseBodies[0]?.workspace_auto_export, true);
      assert.equal(leased.session_id, "sess-1");
      assert.equal(leased.workspace_id, "ws-1");
      assert.equal(leased.workspace_status, "ready");

      const shot = (await client.callTool({
        name: "computer_screenshot",
        arguments: {},
      })) as CallToolResult;
      assert.notEqual(shot.isError, true);
      assert.equal(shot.content.length, 2);
      const imageBlock = shot.content[0];
      assert.equal(imageBlock?.type, "image");
      if (imageBlock?.type !== "image") throw new Error("expected image block");
      assert.equal(imageBlock.mimeType, "image/png");
      assert.equal(imageBlock.data, TINY_PNG_BASE64);
      const infoBlock = shot.content[1];
      assert.equal(infoBlock?.type, "text");
      if (infoBlock?.type !== "text") throw new Error("expected text block");
      const info = JSON.parse(infoBlock.text) as Record<string, unknown>;
      assert.equal(info.session_id, "sess-1");
      assert.equal(info.workspace_id, "ws-1");
      assert.equal(info.workspace_status, "ready");
      assert.equal(infoBlock.text.includes(TINY_PNG_BASE64), false);

      assert.deepEqual(
        await callJson(client, "computer_click", { x: 120, y: 240 }),
        { ok: true }
      );
      assert.deepEqual(actionBodies, [{ type: "click", x: 120, y: 240 }]);

      const parked = await callJson(client, "apron_park");
      assert.equal(parked.parked, true);
      assert.equal(parked.session_id, "sess-1");
      assert.equal(parkCalls.length, 1);

      const acquired = await callJson(client, "apron_acquire");
      assert.equal(acquireBodies.length, 1);
      assert.equal(acquireBodies[0]?.agent_id, "agent-1");
      assert.equal(acquireBodies[0]?.ttl_sec, 600);
      assert.equal(acquired.session_id, "sess-1");
      assert.equal(acquired.workspace_id, "ws-1");
      assert.equal(acquired.workspace_status, "ready");

      const status = await callJson(client, "apron_status");
      assert.equal(status.state, "leased");
      assert.equal(status.session_id, "sess-1");
      assert.equal(status.workspace_id, "ws-1");
      assert.equal(status.workspace_status, "ready");
    } finally {
      await close();
    }
  });
});

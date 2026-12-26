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
  sessionId = "sess-1",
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
    workspace_id: "ws-1",
    workspace_status: "ready",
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

async function callError(
  client: Client,
  name: string,
  args: Record<string, unknown> = {}
): Promise<string> {
  const result = (await client.callTool({
    name,
    arguments: args,
  })) as CallToolResult;
  assert.equal(result.isError, true, `expected ${name} to fail`);
  const block = result.content[0];
  assert.equal(block?.type, "text");
  if (block?.type !== "text") throw new Error("expected text content");
  return block.text;
}

describe("desktop computer tools", () => {
  const tempDirs: string[] = [];
  const sessions: StickySession[] = [];

  function tempStateDir(): string {
    const dir = mkdtempSync(join(tmpdir(), "apron-mcp-computer-"));
    tempDirs.push(dir);
    return dir;
  }

  function createSession(fetchImpl: typeof fetch): StickySession {
    const session = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    sessions.push(session);
    return session;
  }

  afterEach(() => {
    for (const session of sessions.splice(0)) {
      session.stopHeartbeat();
    }
    for (const dir of tempDirs.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("returns screenshot as an image block plus session info text without base64", async () => {
    let screenshotCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "GET /v1/sessions/sess-1/screenshot": () => {
        screenshotCalls += 1;
        return {
          status: 200,
          json: { image: TINY_PNG_BASE64, width: 1280, height: 720 },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      const result = (await client.callTool({
        name: "computer_screenshot",
        arguments: {},
      })) as CallToolResult;
      assert.notEqual(result.isError, true);
      assert.equal(screenshotCalls, 1);
      assert.equal(result.content.length, 2);

      const imageBlock = result.content[0];
      assert.equal(imageBlock?.type, "image");
      if (imageBlock?.type !== "image") throw new Error("expected image block");
      assert.equal(imageBlock.mimeType, "image/png");
      assert.equal(imageBlock.data, TINY_PNG_BASE64);

      const textBlock = result.content[1];
      assert.equal(textBlock?.type, "text");
      if (textBlock?.type !== "text") throw new Error("expected text block");
      assert.equal(textBlock.text.includes(TINY_PNG_BASE64), false);
      const info = JSON.parse(textBlock.text) as Record<string, unknown>;
      assert.equal(info.session_id, "sess-1");
      assert.equal(info.kind, "desktop");
      assert.equal(info.seat_id, "desk1");
      assert.equal(info.expires_at, "2099-01-01T00:00:00Z");
      assert.equal(info.workspace_id, "ws-1");
      assert.equal(info.workspace_status, "ready");
      assert.equal(info.screenshot_width, 1280);
      assert.equal(info.screenshot_height, 720);
    } finally {
      await close();
    }
  });

  it("forwards click, double/right click, move, type, key, and scroll action payloads", async () => {
    const actionBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/action": ({ body }) => {
        actionBodies.push(body as Record<string, unknown>);
        return { status: 200, json: { ok: true } };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      assert.deepEqual(
        await callJson(client, "computer_click", { x: 120, y: 240 }),
        { ok: true }
      );
      assert.deepEqual(
        await callJson(client, "computer_double_click", { x: 10, y: 20 }),
        { ok: true }
      );
      assert.deepEqual(
        await callJson(client, "computer_right_click", { x: 30, y: 40 }),
        { ok: true }
      );
      assert.deepEqual(
        await callJson(client, "computer_move", { x: 50, y: 60 }),
        { ok: true }
      );
      assert.deepEqual(
        await callJson(client, "computer_type", { text: "Hello Apron" }),
        { ok: true }
      );
      assert.deepEqual(await callJson(client, "computer_key", { key: "ctrl+l" }), {
        ok: true,
      });
      assert.deepEqual(
        await callJson(client, "computer_scroll", {
          direction: "up",
          amount: 5,
        }),
        { ok: true }
      );
      assert.deepEqual(await callJson(client, "computer_scroll"), { ok: true });
      assert.deepEqual(
        await callJson(client, "computer_scroll", {
          direction: "down",
          amount: 2,
          x: 100,
          y: 200,
        }),
        { ok: true }
      );

      assert.deepEqual(actionBodies, [
        { type: "click", x: 120, y: 240 },
        { type: "double_click", x: 10, y: 20 },
        { type: "right_click", x: 30, y: 40 },
        { type: "move", x: 50, y: 60 },
        { type: "type", text: "Hello Apron" },
        { type: "key", text: "ctrl+l" },
        { type: "scroll", direction: "up", amount: 5 },
        { type: "scroll", direction: "down", amount: 3 },
        { type: "scroll", direction: "down", amount: 2, x: 100, y: 200 },
      ]);
    } finally {
      await close();
    }
  });

  it("forwards computer_utility op/query/tool/argv/args and returns JSON text", async () => {
    const utilityBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/utility": ({ body }) => {
        const payload = body as Record<string, unknown>;
        utilityBodies.push(payload);
        return {
          status: 200,
          json: { ok: true, op: payload.op, result: { echoed: true } },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      const search = await callJson(client, "computer_utility", {
        op: "search",
        query: "take screenshot",
      });
      assert.equal(search.ok, true);
      assert.equal(search.op, "search");
      assert.deepEqual(search.result, { echoed: true });

      const describe = await callJson(client, "computer_utility", {
        op: "describe",
        tool: "hello-world",
      });
      assert.equal(describe.op, "describe");

      const run = await callJson(client, "computer_utility", {
        op: "run",
        tool: "hello-world",
        argv: ["Hello Apron"],
        args: { "out-file": "note.txt" },
      });
      assert.equal(run.op, "run");

      assert.deepEqual(utilityBodies, [
        { op: "search", query: "take screenshot" },
        { op: "describe", tool: "hello-world" },
        {
          op: "run",
          tool: "hello-world",
          argv: ["Hello Apron"],
          args: { "out-file": "note.txt" },
        },
      ]);
    } finally {
      await close();
    }
  });

  it("requires an active lease before calling desktop tools", async () => {
    let fetchCalls = 0;
    const fetchImpl: typeof fetch = async () => {
      fetchCalls += 1;
      throw new Error("fetch should not be called without an active lease");
    };
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      for (const [name, args] of [
        ["computer_screenshot", {}],
        ["computer_click", { x: 1, y: 2 }],
        ["computer_type", { text: "hi" }],
        ["computer_scroll", {}],
        ["computer_utility", { op: "search", query: "x" }],
      ] as const) {
        const message = await callError(client, name, args);
        assert.match(message, /no active lease/);
        assert.match(message, /apron_lease/);
      }
      assert.equal(fetchCalls, 0);
    } finally {
      await close();
    }
  });

  it("maps an expired session 404 to an actionable acquire hint", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "GET /v1/sessions/sess-1/screenshot": () => ({
        status: 404,
        json: { detail: "session not found or expired" },
      }),
      "POST /v1/sessions/sess-1/action": () => ({
        status: 404,
        json: { detail: "session not found or expired" },
      }),
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      const screenshotError = await callError(client, "computer_screenshot");
      assert.match(screenshotError, /computer_screenshot failed/);
      assert.match(screenshotError, /apron_acquire/);

      const clickError = await callError(client, "computer_click", {
        x: 5,
        y: 6,
      });
      assert.match(clickError, /computer_click failed/);
      assert.match(clickError, /apron_acquire/);
    } finally {
      await close();
    }
  });

  it("rejects computer_utility on a phone seat with a desktop-only error", async () => {
    let utilityCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-phone", { kind: "phone", seat_id: "phone1" }),
      }),
      "POST /v1/sessions/sess-phone/utility": () => {
        utilityCalls += 1;
        return { status: 200, json: { ok: true } };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { kind: "phone" });

      const message = await callError(client, "computer_utility", {
        op: "search",
        query: "screenshot",
      });
      assert.match(message, /desktop-only/);
      assert.equal(utilityCalls, 0);
    } finally {
      await close();
    }
  });

  it("computer_open_url forwards an open_url action with settle_ms", async () => {
    const actionBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/action": ({ body }) => {
        actionBodies.push(body as Record<string, unknown>);
        return { status: 200, json: { ok: true } };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");
      assert.deepEqual(
        await callJson(client, "computer_open_url", {
          url: "https://news.ycombinator.com",
          settle_ms: 1500,
        }),
        { ok: true }
      );
      assert.deepEqual(actionBodies, [
        {
          type: "open_url",
          text: "https://news.ycombinator.com",
          settle_ms: 1500,
        },
      ]);
    } finally {
      await close();
    }
  });

  it("StickySession computer helpers fail clearly without an active lease", async () => {
    const session = createSession(mockGateway({}));
    for (const result of [
      await session.screenshot(),
      await session.action({ type: "move", x: 1, y: 2 }),
      await session.utility({ op: "search", query: "x" }),
    ]) {
      assert.equal(result.success, false);
      assert.match(result.error ?? "", /no active lease/);
      assert.match(result.error ?? "", /apron_lease/);
    }
  });
});

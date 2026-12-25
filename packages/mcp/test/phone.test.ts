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
  sessionId = "sess-phone",
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return {
    session_id: sessionId,
    api_base: `http://gw/v1/sessions/${sessionId}`,
    vnc_url: "http://localhost:6083/watch.html?udid=phone1",
    expires_at: "2099-01-01T00:00:00Z",
    kind: "phone",
    seat_id: "phone1",
    agent_id: "agent-1",
    job_id: "agent-1",
    recording: false,
    workspace_id: null,
    workspace_status: "none",
    seat_work_max_bytes: null,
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

describe("phone computer tools", () => {
  const tempDirs: string[] = [];
  const sessions: StickySession[] = [];

  function tempStateDir(): string {
    const dir = mkdtempSync(join(tmpdir(), "apron-mcp-phone-"));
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

  it("returns observe as an image block plus element-tree JSON text without base64", async () => {
    const observeSearches: string[] = [];
    const elements = [
      {
        ref: "e1",
        text: "Sign in",
        content_desc: "Sign in button",
        bounds: "[100,200][400,300]",
        center: { x: 250, y: 250 },
        clickable: true,
      },
      {
        ref: "e2",
        text: "Email",
        bounds: "[100,400][900,500]",
        clickable: true,
      },
    ];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "GET /v1/sessions/sess-phone/observe": ({ search }) => {
        observeSearches.push(search);
        return {
          status: 200,
          json: {
            ok: true,
            image: TINY_PNG_BASE64,
            elements,
            element_count: elements.length,
            geometry: { width: 1080, height: 2400 },
          },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { kind: "phone" });

      const result = (await client.callTool({
        name: "computer_observe",
        arguments: {},
      })) as CallToolResult;
      assert.notEqual(result.isError, true);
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
      const tree = JSON.parse(textBlock.text) as Record<string, unknown>;
      assert.equal("image" in tree, false);
      assert.deepEqual(tree.elements, elements);
      assert.equal(tree.element_count, 2);
      assert.deepEqual(tree.geometry, { width: 1080, height: 2400 });
      assert.equal(tree.ok, true);

      const capped = (await client.callTool({
        name: "computer_observe",
        arguments: { max_elements: 50 },
      })) as CallToolResult;
      assert.notEqual(capped.isError, true);
      assert.equal(observeSearches[0], "");
      assert.equal(observeSearches[1], "?max_elements=50");
    } finally {
      await close();
    }
  });

  it("returns the client's clear phone-only error for observe on a desktop seat", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      const message = await callError(client, "computer_observe");
      assert.match(message, /computer_observe failed/);
      assert.match(message, /observe is phone-only/);
      assert.match(message, /lease kind=phone/);
    } finally {
      await close();
    }
  });

  it("forwards long_press, swipe, and launch payloads the worker accepts", async () => {
    const actionBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-phone/action": ({ body }) => {
        const payload = body as Record<string, unknown>;
        actionBodies.push(payload);
        return { status: 200, json: { ok: true, type: payload.type } };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { kind: "phone" });

      assert.deepEqual(
        await callJson(client, "computer_long_press", { x: 100, y: 200 }),
        { ok: true, type: "long_press" }
      );
      assert.deepEqual(
        await callJson(client, "computer_long_press", {
          x: 100,
          y: 200,
          duration_ms: 1500,
        }),
        { ok: true, type: "long_press" }
      );
      assert.deepEqual(
        await callJson(client, "computer_swipe", {
          x1: 10,
          y1: 20,
          x2: 30,
          y2: 40,
        }),
        { ok: true, type: "swipe" }
      );
      assert.deepEqual(
        await callJson(client, "computer_swipe", {
          x1: 10,
          y1: 20,
          x2: 30,
          y2: 40,
          duration_ms: 600,
        }),
        { ok: true, type: "swipe" }
      );
      assert.deepEqual(
        await callJson(client, "computer_launch", {
          package: "com.example.app",
        }),
        { ok: true, type: "launch" }
      );
      assert.deepEqual(
        await callJson(client, "computer_launch", {
          package: "com.example.app",
          uri: "https://example.com/deep",
        }),
        { ok: true, type: "launch" }
      );
      assert.deepEqual(
        await callJson(client, "computer_launch", {
          uri: "https://example.com/only",
        }),
        { ok: true, type: "launch" }
      );

      assert.deepEqual(actionBodies, [
        { type: "long_press", x: 100, y: 200 },
        { type: "long_press", x: 100, y: 200, duration_ms: 1500 },
        { type: "swipe", x1: 10, y1: 20, x2: 30, y2: 40 },
        { type: "swipe", x1: 10, y1: 20, x2: 30, y2: 40, duration_ms: 600 },
        { type: "launch", package: "com.example.app" },
        {
          type: "launch",
          package: "com.example.app",
          uri: "https://example.com/deep",
        },
        { type: "launch", uri: "https://example.com/only" },
      ]);
    } finally {
      await close();
    }
  });

  it("enforces duration_ms bounds on long_press and swipe before calling the gateway", async () => {
    let actionCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-phone/action": () => {
        actionCalls += 1;
        return { status: 200, json: { ok: true } };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { kind: "phone" });

      for (const [name, args] of [
        ["computer_long_press", { x: 1, y: 2, duration_ms: 0 }],
        ["computer_long_press", { x: 1, y: 2, duration_ms: 10001 }],
        ["computer_swipe", { x1: 1, y1: 2, x2: 3, y2: 4, duration_ms: 0 }],
        ["computer_swipe", { x1: 1, y1: 2, x2: 3, y2: 4, duration_ms: 10001 }],
      ] as const) {
        const message = await callError(client, name, args);
        assert.match(message, /duration_ms|validation|invalid/i);
      }
      assert.equal(actionCalls, 0);
    } finally {
      await close();
    }
  });

  it("requires an active lease before calling phone tools", async () => {
    let fetchCalls = 0;
    const fetchImpl: typeof fetch = async () => {
      fetchCalls += 1;
      throw new Error("fetch should not be called without an active lease");
    };
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      for (const [name, args] of [
        ["computer_observe", {}],
        ["computer_long_press", { x: 1, y: 2 }],
        ["computer_swipe", { x1: 1, y1: 2, x2: 3, y2: 4 }],
        ["computer_launch", { package: "com.example.app" }],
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

  it("maps gateway failures on phone actions through mapClientError", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-phone/action": ({ body }) => {
        const payload = body as Record<string, unknown>;
        if (payload.type === "swipe") {
          return {
            status: 404,
            json: { detail: "session not found or expired" },
          };
        }
        return {
          status: 500,
          json: { detail: "adb: device offline" },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { kind: "phone" });

      const swipeError = await callError(client, "computer_swipe", {
        x1: 1,
        y1: 2,
        x2: 3,
        y2: 4,
      });
      assert.match(swipeError, /computer_swipe failed/);
      assert.match(swipeError, /apron_acquire/);

      const pressError = await callError(client, "computer_long_press", {
        x: 1,
        y: 2,
      });
      assert.match(pressError, /computer_long_press failed/);
      assert.match(pressError, /adb: device offline/);
    } finally {
      await close();
    }
  });

  it("StickySession.observe fails clearly without an active lease", async () => {
    const session = createSession(mockGateway({}));
    const result = await session.observe();
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /no active lease/);
    assert.match(result.error ?? "", /apron_lease/);
  });
});

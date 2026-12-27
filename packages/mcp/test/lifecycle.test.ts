import assert from "node:assert/strict";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, it } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import type { ComputerEngineAction } from "@useapron/client";
import { createApronServer } from "../src/server.js";
import { StickySession, type StickySessionEngine } from "../src/session.js";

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

describe("apron lifecycle tools", () => {
  const tempDirs: string[] = [];
  const sessions: StickySession[] = [];

  function tempStateDir(): string {
    const dir = mkdtempSync(join(tmpdir(), "apron-mcp-lifecycle-"));
    tempDirs.push(dir);
    return dir;
  }

  function createSession(
    fetchImpl: typeof fetch,
    extra: { token?: string } = {}
  ): StickySession {
    const session = new StickySession({
      gatewayUrl: "http://gw",
      token: extra.token,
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

  it("forwards seat_id and workspace params on apron_lease and waits for the workspace import", async () => {
    const leaseCalls: Array<{
      body: Record<string, unknown>;
      headers: Headers;
    }> = [];
    let heartbeatCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body, headers }) => {
        leaseCalls.push({
          body: body as Record<string, unknown>,
          headers,
        });
        return {
          status: 200,
          json: leaseJson("sess-ws", {
            seat_id: "desk-7",
            recording: true,
            record_video: true,
            workspace_id: "ws-1",
            workspace_status: "importing",
            seat_work_max_bytes: 1048576,
          }),
        };
      },
      "POST /v1/sessions/sess-ws/heartbeat": () => {
        heartbeatCalls += 1;
        return {
          status: 200,
          json: leaseJson("sess-ws", {
            seat_id: "desk-7",
            recording: true,
            record_video: true,
            workspace_id: "ws-1",
            workspace_status: "ready",
            seat_work_max_bytes: 1048576,
          }),
        };
      },
    });
    const session = createSession(fetchImpl, { token: "super-secret-token" });
    const { client, close } = await connectServer(session);
    try {
      const payload = await callJson(client, "apron_lease", {
        kind: "desktop",
        seat_id: "desk-7",
        job_id: "job-42",
        agent_id: "host-agent",
        ttl_sec: 900,
        record: true,
        record_video: true,
        workspace_id: "ws-1",
        workspace_auto_export: true,
        seat_work_max_bytes: 1048576,
        workspace_timeout_ms: 500,
      });

      assert.equal(leaseCalls.length, 1);
      assert.equal(heartbeatCalls, 1);
      const sent = leaseCalls[0]!;
      assert.equal(
        sent.headers.get("Authorization"),
        "Bearer super-secret-token"
      );
      assert.equal(sent.headers.get("X-Job-Id"), "job-42");
      assert.deepEqual(sent.body, {
        agent_id: "host-agent",
        job_id: "job-42",
        ttl_sec: 900,
        kind: "desktop",
        seat_id: "desk-7",
        record: true,
        record_video: true,
        workspace_id: "ws-1",
        workspace_auto_export: true,
        seat_work_max_bytes: 1048576,
      });

      assert.equal(payload.session_id, "sess-ws");
      assert.equal(payload.kind, "desktop");
      assert.equal(payload.seat_id, "desk-7");
      assert.equal(payload.vnc_url, "http://localhost:6081/vnc.html");
      assert.equal(payload.expires_at, "2099-01-01T00:00:00Z");
      assert.equal(payload.recording, true);
      assert.equal(payload.record_video, true);
      assert.equal(payload.workspace_id, "ws-1");
      assert.equal(payload.workspace_status, "ready");
      assert.equal(payload.seat_work_max_bytes, 1048576);
      assert.equal(payload.hint, undefined);
      assert.equal(JSON.stringify(payload).includes("super-secret-token"), false);

      const status = await callJson(client, "apron_status");
      assert.equal(status.record_video, true);
      assert.equal(status.recording, true);
    } finally {
      await close();
    }
  });

  it("parks, acquires (persisted id), heartbeats, recycles, and reports status", async () => {
    const leaseBodies: Array<Record<string, unknown>> = [];
    const heartbeatBodies: Array<Record<string, unknown>> = [];
    const acquireBodies: Array<Record<string, unknown>> = [];
    const releaseCalls: string[] = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        leaseBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: "ready",
            seat_work_max_bytes: 268435456,
          }),
        };
      },
      "POST /v1/sessions/sess-1/heartbeat": ({ body }) => {
        heartbeatBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson("sess-1", {
            expires_at: "2099-01-01T00:05:00Z",
            workspace_id: "ws-1",
            workspace_status: "ready",
            seat_work_max_bytes: 268435456,
          }),
        };
      },
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        if (search.includes("recycle=true")) {
          releaseCalls.push("recycle");
          return {
            status: 200,
            json: { ok: true, recycled: true, session_id: "sess-1" },
          };
        }
        releaseCalls.push("park");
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
            seat_work_max_bytes: 268435456,
          }),
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const idle = await callJson(client, "apron_status");
      assert.equal(idle.state, "idle");
      assert.equal(idle.leased, false);
      assert.equal(idle.session_id, null);
      assert.equal(idle.parked_session_id, null);
      assert.match(String(idle.message ?? ""), /No active or parked session/i);

      const leased = await callJson(client, "apron_lease");
      assert.equal(leased.session_id, "sess-1");
      assert.equal(leaseBodies.length, 1);
      assert.equal(leaseBodies[0]?.agent_id, "agent-1");
      assert.match(String(leaseBodies[0]?.job_id), /^mcp-[0-9a-f]{16}$/);
      assert.equal(leaseBodies[0]?.ttl_sec, 600);
      assert.equal(leaseBodies[0]?.workspace_id, undefined);

      const active = await callJson(client, "apron_status");
      assert.equal(active.state, "leased");
      assert.equal(active.leased, true);
      assert.equal(active.session_id, "sess-1");
      assert.equal(active.kind, "desktop");
      assert.equal(active.seat_id, "desk1");
      assert.equal(active.vnc_url, "http://localhost:6081/vnc.html");
      assert.equal(active.expires_at, "2099-01-01T00:00:00Z");
      assert.equal(active.recording, false);
      assert.equal(active.record_video, null);
      assert.equal(active.workspace_id, "ws-1");
      assert.equal(active.workspace_status, "ready");
      assert.equal(active.seat_work_max_bytes, 268435456);

      const heartbeat = await callJson(client, "apron_heartbeat", {
        ttl_sec: 300,
      });
      assert.equal(heartbeatBodies.length, 1);
      assert.equal(heartbeatBodies[0]?.ttl_sec, 300);
      assert.equal(heartbeat.session_id, "sess-1");
      assert.equal(heartbeat.expires_at, "2099-01-01T00:05:00Z");

      const parked = await callJson(client, "apron_park");
      assert.equal(parked.parked, true);
      assert.equal(parked.session_id, "sess-1");
      assert.equal(parked.vnc_url, "http://localhost:6081/vnc.html");
      assert.deepEqual(releaseCalls, ["park"]);
      const parkedStatus = await callJson(client, "apron_status");
      assert.equal(parkedStatus.state, "parked");
      assert.equal(parkedStatus.leased, false);
      assert.equal(parkedStatus.session_id, null);
      assert.equal(parkedStatus.parked_session_id, "sess-1");

      const acquired = await callJson(client, "apron_acquire");
      assert.equal(acquireBodies.length, 1);
      assert.equal(acquireBodies[0]?.agent_id, "agent-1");
      assert.equal(acquired.session_id, "sess-1");
      assert.equal(acquired.workspace_id, "ws-1");
      assert.equal(acquired.workspace_status, "ready");
      assert.equal((await callJson(client, "apron_status")).state, "leased");

      await callJson(client, "apron_park");
      const recycled = await callJson(client, "apron_recycle");
      assert.equal(recycled.recycled, true);
      assert.equal(recycled.session_id, "sess-1");
      assert.deepEqual(releaseCalls, ["park", "park", "recycle"]);
      const afterRecycle = await callJson(client, "apron_status");
      assert.equal(afterRecycle.state, "idle");
      assert.equal(afterRecycle.parked_session_id, null);
      assert.equal(existsSync(session.getStateFilePath()), false);
    } finally {
      await close();
    }
  });

  it("apron_recycle passes through seat_state_exported and seat_state_error while keeping existing keys", async () => {
    const recycleResponses = [
      {
        status: 200,
        json: {
          ok: true,
          session_id: "sess-snap",
          recycled: true,
          seat_state_exported: true,
        },
      },
      {
        status: 200,
        json: {
          ok: true,
          session_id: "sess-snap",
          recycled: true,
          seat_state_exported: false,
          seat_state_error: "seat state export failed: workspace missing",
        },
      },
      {
        status: 200,
        json: { ok: true, session_id: "sess-snap", recycled: true },
      },
    ];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-snap", {
          workspace_id: "ws-snap",
          workspace_status: "ready",
          preserve_state: true,
          seat_state_status: "ready",
        }),
      }),
      "DELETE /v1/sessions/sess-snap": ({ search }) => {
        if (search.includes("recycle=true")) {
          return recycleResponses.shift()!;
        }
        return {
          status: 200,
          json: { ok: true, parked: true, session_id: "sess-snap" },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const leaseOptions = {
        workspace_id: "ws-snap",
        preserve_state: true,
      };

      await callJson(client, "apron_lease", leaseOptions);
      const status = await callJson(client, "apron_status");
      assert.equal(status.preserve_state, true);
      assert.equal(status.seat_state_status, "ready");

      const exported = await callJson(client, "apron_recycle");
      assert.deepEqual(exported, {
        ok: true,
        recycled: true,
        session_id: "sess-snap",
        seat_state_exported: true,
      });

      await callJson(client, "apron_lease", leaseOptions);
      const exportFailed = await callJson(client, "apron_recycle");
      assert.deepEqual(exportFailed, {
        ok: true,
        recycled: true,
        session_id: "sess-snap",
        seat_state_exported: false,
        seat_state_error: "seat state export failed: workspace missing",
      });

      await callJson(client, "apron_lease");
      const noExport = await callJson(client, "apron_recycle");
      assert.deepEqual(noExport, {
        ok: true,
        recycled: true,
        session_id: "sess-snap",
      });
      assert.equal("seat_state_exported" in noExport, false);
      assert.equal("seat_state_error" in noExport, false);
    } finally {
      await close();
    }
  });

  it("strips ephemeral watch credentials from parked vnc_url but keeps leased URLs intact", async () => {
    const leasedVncUrl =
      "http://localhost:6081/watch.html?autoconnect=1&resize=scale&path=&token=view-token-1&expires_at=2099-01-01T00:00:00Z";
    const rotatedVncUrl =
      "http://localhost:6081/watch.html?autoconnect=1&resize=scale&path=&token=view-token-2&expires_at=2099-01-01T00:05:00Z";
    const strippedVncUrl =
      "http://localhost:6081/watch.html?autoconnect=1&resize=scale&path=";
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-vnc", { vnc_url: leasedVncUrl }),
      }),
      "DELETE /v1/sessions/sess-vnc": ({ search }) => {
        if (search.includes("recycle=true")) {
          return {
            status: 200,
            json: { ok: true, session_id: "sess-vnc", recycled: true },
          };
        }
        return {
          status: 200,
          json: { ok: true, parked: true, session_id: "sess-vnc" },
        };
      },
      "POST /v1/sessions/sess-vnc/acquire": () => ({
        status: 200,
        json: leaseJson("sess-vnc", { vnc_url: rotatedVncUrl }),
      }),
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const leased = await callJson(client, "apron_lease");
      assert.equal(leased.vnc_url, leasedVncUrl);
      assert.equal((await callJson(client, "apron_status")).vnc_url, leasedVncUrl);

      const parked = await callJson(client, "apron_park");
      assert.equal(parked.vnc_url, strippedVncUrl);
      assert.equal(String(parked.vnc_url).includes("token="), false);
      const parkedStatus = await callJson(client, "apron_status");
      assert.equal(parkedStatus.state, "parked");
      assert.equal(parkedStatus.vnc_url, strippedVncUrl);
      assert.equal(String(parkedStatus.vnc_url).includes("expires_at="), false);

      const acquired = await callJson(client, "apron_acquire");
      assert.equal(acquired.vnc_url, rotatedVncUrl);
      assert.equal(
        (await callJson(client, "apron_status")).vnc_url,
        rotatedVncUrl
      );

      await callJson(client, "apron_recycle");
    } finally {
      await close();
    }
  });

  it("apron_reset resets the active lease without releasing it and requires a lease", async () => {
    const resetCalls: Array<{ body: unknown; headers: Headers }> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson("sess-1") }),
      "POST /v1/sessions/sess-1/reset": ({ body, headers }) => {
        resetCalls.push({ body, headers });
        return {
          status: 200,
          json: { ok: true, reset: true, worker: "desk1" },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const idle = await callError(client, "apron_reset");
      assert.match(idle, /no active lease/i);
      assert.match(idle, /apron_lease/);
      assert.equal(resetCalls.length, 0);

      await callJson(client, "apron_lease");
      const payload = await callJson(client, "apron_reset");
      assert.equal(resetCalls.length, 1);
      assert.equal(payload.reset, true);
      assert.equal(payload.session_id, "sess-1");
      assert.equal(payload.ok, true);
      assert.equal(payload.worker, "desk1");

      // The lease stays held after a reset.
      const status = await callJson(client, "apron_status");
      assert.equal(status.state, "leased");
      assert.equal(status.session_id, "sess-1");
    } finally {
      await close();
    }
  });

  it("acquire honors an explicit session_id without a parked session", async () => {
    const actions: ComputerEngineAction[] = [];
    const engine: StickySessionEngine = {
      execute(action) {
        actions.push(action);
        if (action.type === "acquire") {
          return Promise.resolve({
            success: true,
            data: leaseJson("sess-9", {
              workspace_id: "ws-9",
              workspace_status: "ready",
            }),
          });
        }
        return Promise.resolve({
          success: false,
          error: `unexpected action ${action.type}`,
        });
      },
    };
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    sessions.push(session);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_status");
      assert.equal(actions.length, 0);

      const payload = await callJson(client, "apron_acquire", {
        session_id: "sess-9",
      });
      assert.equal(actions.length, 1);
      assert.equal(actions[0]?.type, "acquire");
      assert.equal(actions[0]?.params.session_id, "sess-9");
      assert.equal(payload.session_id, "sess-9");
      assert.equal(payload.workspace_id, "ws-9");
      assert.equal(payload.workspace_status, "ready");
    } finally {
      await close();
    }
  });

  it("returns actionable local precondition errors without calling the gateway", async () => {
    let executeCalls = 0;
    const engine: StickySessionEngine = {
      execute() {
        executeCalls += 1;
        return Promise.resolve({
          success: false,
          error: "engine should not be called",
        });
      },
    };
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    sessions.push(session);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_status");

      const park = await callError(client, "apron_park");
      assert.match(park, /no active lease/i);
      assert.match(park, /apron_lease/);

      const heartbeat = await callError(client, "apron_heartbeat");
      assert.match(heartbeat, /no active lease/i);

      const acquire = await callError(client, "apron_acquire");
      assert.match(acquire, /no parked session/i);

      const recycle = await callError(client, "apron_recycle");
      assert.match(recycle, /no active or parked session/i);

      assert.equal(executeCalls, 0);
    } finally {
      await close();
    }
  });

  it("refuses a second lease while one is active", async () => {
    let leaseCalls = 0;
    let acquireCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => {
        leaseCalls += 1;
        return { status: 200, json: leaseJson() };
      },
      "POST /v1/sessions/sess-1/acquire": () => {
        acquireCalls += 1;
        return { status: 200, json: leaseJson() };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease");

      const secondLease = await callError(client, "apron_lease");
      assert.match(secondLease, /already leased session sess-1/i);
      assert.match(secondLease, /apron_park or apron_recycle/);

      const acquireWhileLeased = await callError(client, "apron_acquire");
      assert.match(acquireWhileLeased, /already leased session sess-1/i);

      assert.equal(leaseCalls, 1);
      assert.equal(acquireCalls, 0);
    } finally {
      await close();
    }
  });

  it("maps failed lease responses (429 and 409) to actionable errors", async () => {
    const responses: Array<{
      status: number;
      json: Record<string, unknown>;
      headers?: Record<string, string>;
    }> = [
      {
        status: 429,
        json: { detail: { code: "rate_limited", message: "slow down" } },
        headers: { "Retry-After": "7" },
      },
      {
        status: 409,
        json: { detail: { code: "workspace_not_ready" } },
      },
    ];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => responses.shift()!,
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const rateLimited = await callError(client, "apron_lease");
      assert.match(rateLimited, /^apron_lease failed: /);
      assert.match(rateLimited, /Rate limited by the gateway/i);
      assert.match(rateLimited, /Retry after 7 seconds/i);

      const notReady = await callError(client, "apron_lease", {
        workspace_id: "ws-1",
      });
      assert.match(notReady, /^apron_lease failed: /);
      assert.match(notReady, /still importing/i);
      assert.match(notReady, /apron_wait_workspace/);

      assert.equal((await callJson(client, "apron_status")).state, "idle");
    } finally {
      await close();
    }
  });
});

import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, it } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import type { ComputerEngineAction, ComputerResult } from "@useapron/client";
import { createApronServer } from "../src/server.js";
import {
  DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS,
  MAX_WORKSPACE_WAIT_TIMEOUT_MS,
  StickySession,
  type StickySessionEngine,
} from "../src/session.js";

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

describe("apron workspace tools", () => {
  const tempDirs: string[] = [];
  const sessions: StickySession[] = [];

  function tempStateDir(): string {
    const dir = mkdtempSync(join(tmpdir(), "apron-mcp-workspace-"));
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

  it("apron_lease waits for a workspace import to become ready", async () => {
    const leaseBodies: Array<Record<string, unknown>> = [];
    let heartbeatCalls = 0;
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
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeatCalls += 1;
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: "ready",
          }),
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const payload = await callJson(client, "apron_lease", {
        workspace_id: "ws-1",
        workspace_timeout_ms: 2000,
      });
      assert.equal(heartbeatCalls, 1);
      assert.equal(leaseBodies.length, 1);
      assert.equal(leaseBodies[0]?.agent_id, "agent-1");
      assert.match(String(leaseBodies[0]?.job_id), /^mcp-[0-9a-f]{16}$/);
      assert.equal(leaseBodies[0]?.ttl_sec, 600);
      assert.equal(leaseBodies[0]?.workspace_id, "ws-1");
      assert.equal(payload.workspace_id, "ws-1");
      assert.equal(payload.workspace_status, "ready");
      assert.equal(payload.hint, undefined);
      assert.equal((await callJson(client, "apron_status")).workspace_status, "ready");
    } finally {
      await close();
    }
  });

  it("apron_lease returns importing with a wait hint when the bounded wait times out", async () => {
    let heartbeatCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "importing",
        }),
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeatCalls += 1;
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: "importing",
          }),
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const payload = await callJson(client, "apron_lease", {
        workspace_id: "ws-1",
        workspace_timeout_ms: 30,
      });
      assert.ok(heartbeatCalls >= 1);
      assert.equal(payload.workspace_id, "ws-1");
      assert.equal(payload.workspace_status, "importing");
      assert.match(String(payload.hint ?? ""), /workspace import is still in progress/i);
      assert.match(String(payload.hint ?? ""), /apron_wait_workspace/);
      // The lease itself succeeded: the seat stays leased while the import runs.
      const status = await callJson(client, "apron_status");
      assert.equal(status.state, "leased");
      assert.equal(status.workspace_status, "importing");
    } finally {
      await close();
    }
  });

  it("apron_wait_workspace polls the active lease until ready", async () => {
    let heartbeats = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "importing",
        }),
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeats += 1;
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: heartbeats >= 2 ? "ready" : "importing",
          }),
        };
      },
    });
    const session = createSession(fetchImpl);
    // Lease directly so the import stays in flight for the tool to wait on.
    const leased = await session.lease({ workspaceId: "ws-1" });
    assert.equal(leased.success, true);
    const { client, close } = await connectServer(session);
    try {
      const payload = await callJson(client, "apron_wait_workspace", {
        timeout_ms: 200,
      });
      assert.ok(heartbeats >= 2);
      assert.equal(payload.session_id, "sess-1");
      assert.equal(payload.workspace_id, "ws-1");
      assert.equal(payload.workspace_status, "ready");
      assert.equal((await callJson(client, "apron_status")).workspace_status, "ready");
    } finally {
      await close();
    }
  });

  it("apron_wait_workspace requires an active lease", async () => {
    let executeCalls = 0;
    const engine: StickySessionEngine = {
      execute() {
        executeCalls += 1;
        return Promise.resolve({ success: false, error: "engine should not be called" });
      },
    };
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      log: () => {},
    });
    sessions.push(session);
    const { client, close } = await connectServer(session);
    try {
      const text = await callError(client, "apron_wait_workspace");
      assert.match(text, /no active lease/i);
      assert.match(text, /apron_lease/);
      assert.equal(executeCalls, 0);
    } finally {
      await close();
    }
  });

  it("forwards create, list, get, and fork without needing a lease", async () => {
    const createBodies: Array<Record<string, unknown>> = [];
    const forkBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/workspaces": ({ body }) => {
        createBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: { id: "ws-a", label: "demo", artifact_count: 0 },
        };
      },
      "GET /v1/workspaces": () => ({
        status: 200,
        json: { workspaces: [{ id: "ws-a", label: "demo" }] },
      }),
      "GET /v1/workspaces/ws-a": () => ({
        status: 200,
        json: { id: "ws-a", label: "demo", used_bytes: 0, artifacts: [] },
      }),
      "POST /v1/workspaces/ws-a/fork": ({ body }) => {
        forkBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: { id: "ws-b", label: "forked" },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      assert.equal(session.hasActiveLease(), false);

      const created = await callJson(client, "apron_workspace_create", {
        label: "demo",
      });
      assert.equal(created.id, "ws-a");
      assert.equal(created.label, "demo");

      const createdUnlabelled = await callJson(client, "apron_workspace_create");
      assert.equal(createdUnlabelled.id, "ws-a");
      assert.deepEqual(createBodies, [{ label: "demo" }, {}]);

      const listed = await callJson(client, "apron_workspace_list");
      assert.deepEqual(listed, { workspaces: [{ id: "ws-a", label: "demo" }] });

      const got = await callJson(client, "apron_workspace_get", {
        workspace_id: "ws-a",
      });
      assert.equal(got.id, "ws-a");
      assert.deepEqual(got.artifacts, []);

      const forked = await callJson(client, "apron_workspace_fork", {
        workspace_id: "ws-a",
        label: "forked",
      });
      assert.equal(forked.id, "ws-b");
      assert.deepEqual(forkBodies, [{ label: "forked" }]);
    } finally {
      await close();
    }
  });

  it("export and import require an active lease and forward the workspace id", async () => {
    const exportBodies: Array<Record<string, unknown>> = [];
    const importBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "ready",
        }),
      }),
      "POST /v1/sessions/sess-1/workspace/export": ({ body }) => {
        exportBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: { ok: true, workspace: { id: "ws-1" }, exported_files: 2 },
        };
      },
      "POST /v1/sessions/sess-1/workspace/import": ({ body }) => {
        importBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: { ok: true, workspace_id: "ws-1", import: { files: 2 } },
        };
      },
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const exportIdle = await callError(client, "apron_workspace_export", {
        workspace_id: "ws-1",
      });
      assert.match(exportIdle, /no active lease/i);
      assert.match(exportIdle, /apron_lease/);
      const importIdle = await callError(client, "apron_workspace_import", {
        workspace_id: "ws-1",
      });
      assert.match(importIdle, /no active lease/i);

      await callJson(client, "apron_lease", { workspace_id: "ws-1" });

      const exported = await callJson(client, "apron_workspace_export", {
        workspace_id: "ws-1",
      });
      assert.equal(exported.exported_files, 2);
      assert.deepEqual(exportBodies, [{ workspace_id: "ws-1" }]);

      const imported = await callJson(client, "apron_workspace_import", {
        workspace_id: "ws-1",
      });
      assert.equal(imported.workspace_id, "ws-1");
      assert.deepEqual(importBodies, [{ workspace_id: "ws-1" }]);
    } finally {
      await close();
    }
  });

  it("maps 409 workspace_not_ready and 404 workspace-not-found errors", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "ready",
        }),
      }),
      "POST /v1/sessions/sess-1/workspace/export": () => ({
        status: 409,
        json: { detail: { code: "workspace_not_ready" } },
      }),
      "GET /v1/workspaces/missing": () => ({
        status: 404,
        json: { detail: "workspace not found" },
      }),
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      await callJson(client, "apron_lease", { workspace_id: "ws-1" });

      const notReady = await callError(client, "apron_workspace_export", {
        workspace_id: "ws-1",
      });
      assert.match(notReady, /^apron_workspace_export failed: /);
      assert.match(notReady, /still importing/i);
      assert.match(notReady, /apron_wait_workspace/);

      const missing = await callError(client, "apron_workspace_get", {
        workspace_id: "missing",
      });
      assert.match(missing, /^apron_workspace_get failed: /);
      assert.match(missing, /workspace not found/i);
      assert.doesNotMatch(missing, /apron_acquire/);
    } finally {
      await close();
    }
  });

  it("StickySession workspace helpers guard active lease and bound wait timeouts", async () => {
    const actions: ComputerEngineAction[] = [];
    const engine: StickySessionEngine = {
      execute(action): Promise<ComputerResult> {
        actions.push(action);
        if (action.type === "lease") {
          return Promise.resolve({
            success: true,
            data: leaseJson("sess-1", {
              workspace_id: "ws-1",
              workspace_status: "importing",
            }),
          });
        }
        if (action.type === "wait_workspace") {
          return Promise.resolve({
            success: true,
            data: {
              session_id: "sess-1",
              workspace_id: "ws-1",
              workspace_status: "ready",
            },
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
      stateDir: tempStateDir(),
      log: () => {},
    });
    sessions.push(session);

    const idleWait = await session.waitWorkspace();
    assert.equal(idleWait.success, false);
    assert.match(idleWait.error ?? "", /no active lease/i);
    const idleExport = await session.workspaceExport("ws-1");
    assert.equal(idleExport.success, false);
    assert.match(idleExport.error ?? "", /no active lease/i);
    const idleImport = await session.workspaceImport("ws-1");
    assert.equal(idleImport.success, false);
    assert.match(idleImport.error ?? "", /no active lease/i);
    assert.equal(actions.length, 0);

    await session.lease({ workspaceId: "ws-1" });
    await session.waitWorkspace();
    await session.waitWorkspace({ timeoutMs: 999_999 });
    const waits = actions.filter((action) => action.type === "wait_workspace");
    assert.equal(waits.length, 2);
    assert.equal(waits[0]?.params.timeout_ms, DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS);
    assert.equal(waits[1]?.params.timeout_ms, MAX_WORKSPACE_WAIT_TIMEOUT_MS);
  });

  it("apron_wait_workspace emits progress notifications when the host provides a token", async () => {
    let heartbeats = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "importing",
        }),
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeats += 1;
        return {
          status: 200,
          json: leaseJson("sess-1", {
            workspace_id: "ws-1",
            workspace_status: heartbeats >= 2 ? "ready" : "importing",
          }),
        };
      },
    });
    const session = createSession(fetchImpl);
    const leased = await session.lease({ workspaceId: "ws-1" });
    assert.equal(leased.success, true);
    const { client, close } = await connectServer(session);
    try {
      const progress: Array<{
        progress: number;
        total?: number;
        message?: string;
      }> = [];
      const result = (await client.callTool(
        { name: "apron_wait_workspace", arguments: { timeout_ms: 400 } },
        undefined,
        { onprogress: (update) => progress.push(update) }
      )) as CallToolResult;
      assert.notEqual(result.isError, true);
      const block = result.content[0];
      assert.equal(block?.type, "text");
      if (block?.type !== "text") throw new Error("expected text content");
      assert.equal(JSON.parse(block.text).workspace_status, "ready");

      assert.ok(progress.length >= 2, `expected >= 2 progress updates, got ${progress.length}`);
      assert.match(String(progress[0]?.message ?? ""), /importing/);
      assert.match(
        String(progress[progress.length - 1]?.message ?? ""),
        /ready/
      );
      for (let i = 1; i < progress.length; i += 1) {
        assert.ok(
          progress[i]!.progress > progress[i - 1]!.progress,
          "progress values must strictly increase"
        );
      }
    } finally {
      await close();
    }
  });

  it("apron_lease emits progress notifications while waiting on workspace import", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "importing",
        }),
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => ({
        status: 200,
        json: leaseJson("sess-1", {
          workspace_id: "ws-1",
          workspace_status: "ready",
        }),
      }),
    });
    const session = createSession(fetchImpl);
    const { client, close } = await connectServer(session);
    try {
      const progress: Array<{
        progress: number;
        total?: number;
        message?: string;
      }> = [];
      const result = (await client.callTool(
        {
          name: "apron_lease",
          arguments: { workspace_id: "ws-1", workspace_timeout_ms: 500 },
        },
        undefined,
        { onprogress: (update) => progress.push(update) }
      )) as CallToolResult;
      assert.notEqual(result.isError, true);
      const block = result.content[0];
      assert.equal(block?.type, "text");
      if (block?.type !== "text") throw new Error("expected text content");
      assert.equal(JSON.parse(block.text).workspace_status, "ready");

      assert.ok(progress.length >= 2, `expected >= 2 progress updates, got ${progress.length}`);
      assert.match(String(progress[0]?.message ?? ""), /importing/);
      assert.match(
        String(progress[progress.length - 1]?.message ?? ""),
        /ready/
      );
      for (let i = 1; i < progress.length; i += 1) {
        assert.ok(progress[i]!.progress > progress[i - 1]!.progress);
      }
    } finally {
      await close();
    }
  });
});

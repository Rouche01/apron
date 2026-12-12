import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { runSeatSession } from "../src/session.js";
import { defaultSeatTiming } from "../src/timing.js";
import type { SeatDecision } from "../src/types.js";

type RouteHandler = (req: {
  method: string;
  path: string;
  search: string;
  body: unknown;
}) => { status: number; json?: unknown };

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
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const result = handler({
      method,
      path: url.pathname,
      search: url.search,
      body,
    });
    return new Response(
      result.json !== undefined ? JSON.stringify(result.json) : null,
      {
        status: result.status,
        headers: { "Content-Type": "application/json" },
      }
    );
  };
}

function leaseJson(extra: Record<string, unknown> = {}) {
  return {
    session_id: "sess-1",
    api_base: "http://gw/v1/sessions/sess-1",
    vnc_url: "http://localhost:6080/vnc.html",
    expires_at: "2099-01-01T00:00:00Z",
    ...extra,
  };
}

function scripted(decisions: SeatDecision[]) {
  let i = 0;
  return {
    async decide(): Promise<SeatDecision> {
      if (i >= decisions.length) {
        return { kind: "done", reason: "exhausted" };
      }
      return decisions[i++]!;
    },
  };
}

const timing = defaultSeatTiming({
  exitRateMu: 0,
  minMs: 0,
  maxMs: 0,
  actionRateLambda: 1,
});

describe("runSeatSession", () => {
  it("leases once with record, screenshots, and parks", async () => {
    const leaseBodies: unknown[] = [];
    let screenshotGets = 0;
    let deleteCalls = 0;

    const result = await runSeatSession({
      baseUrl: "http://gw",
      token: "tok",
      agentId: "agent-1",
      jobId: "job-1",
      record: true,
      goal: { text: "confirm page" },
      timing,
      decide: scripted([{ kind: "done", reason: "ok" }]),
      maxIterations: 3,
      sleep: async () => {},
      fetch: mockGateway({
        "POST /v1/sessions": ({ body }) => {
          leaseBodies.push(body);
          return {
            status: 200,
            json: leaseJson({ recording: true, kind: "desktop" }),
          };
        },
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "GET /v1/sessions/sess-1/screenshot": () => {
          screenshotGets += 1;
          return { status: 200, json: { image: "png-b64" } };
        },
        "DELETE /v1/sessions/sess-1": () => {
          deleteCalls += 1;
          return { status: 200, json: { ok: true, parked: true } };
        },
      }),
    });

    assert.equal(result.success, true);
    assert.equal(result.stoppedReason, "done");
    assert.equal(leaseBodies.length, 1);
    assert.deepEqual(leaseBodies[0], {
      agent_id: "agent-1",
      job_id: "job-1",
      ttl_sec: 600,
      record: true,
    });
    assert.equal(screenshotGets, 1);
    assert.equal(deleteCalls, 1);
    assert.equal(result.vncUrl, "http://localhost:6080/vnc.html");
  });

  it("navigates when startUrl is set before the loop", async () => {
    const actions: Array<{ type?: string; text?: string }> = [];
    let beforeExtra = false;

    const result = await runSeatSession({
      baseUrl: "http://gw",
      startUrl: "https://example.com",
      startUrlSettleMs: 0,
      goal: { text: "open example" },
      timing,
      decide: scripted([{ kind: "done", reason: "landed" }]),
      maxIterations: 2,
      sleep: async () => {},
      beforeLoop: async () => {
        beforeExtra = true;
        return { success: true };
      },
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "POST /v1/sessions/sess-1/action": ({ body }) => {
          // ComputerEngine posts the action payload as the JSON body.
          const action = body as { type?: string; text?: string };
          if (action?.type) actions.push(action);
          return { status: 200, json: { ok: true } };
        },
        "GET /v1/sessions/sess-1/screenshot": () => ({
          status: 200,
          json: { image: "png-b64" },
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true, parked: true },
        }),
      }),
    });

    assert.equal(result.success, true);
    assert.equal(beforeExtra, true);
    assert.deepEqual(
      actions.map((a) => a.type),
      ["key", "type", "key"]
    );
    assert.equal(actions[0]?.text, "ctrl+l");
    assert.equal(actions[1]?.text, "https://example.com");
    assert.equal(actions[2]?.text, "Return");
  });

  it("uses observe capture for phone leaseKind by default", async () => {
    let observeGets = 0;
    let screenshotGets = 0;

    const result = await runSeatSession({
      baseUrl: "http://gw",
      leaseKind: "phone",
      goal: { text: "open settings" },
      timing,
      decide: scripted([{ kind: "done", reason: "ok" }]),
      maxIterations: 2,
      sleep: async () => {},
      fetch: mockGateway({
        "POST /v1/sessions": ({ body }) => {
          assert.equal((body as { kind?: string }).kind, "phone");
          return {
            status: 200,
            json: leaseJson({ kind: "phone", seat_id: "phone-1" }),
          };
        },
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson({ kind: "phone" }),
        }),
        "GET /v1/sessions/sess-1/observe": () => {
          observeGets += 1;
          return {
            status: 200,
            json: {
              image: "png-b64",
              elements: [{ ref: "e1", text: "Settings", clickable: true }],
              element_count: 1,
            },
          };
        },
        "GET /v1/sessions/sess-1/screenshot": () => {
          screenshotGets += 1;
          return { status: 200, json: { image: "png-b64" } };
        },
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true, parked: true },
        }),
      }),
    });

    assert.equal(result.success, true);
    assert.equal(observeGets, 1);
    assert.equal(screenshotGets, 0);
    assert.equal(result.steps[0]?.observationAt != null, true);
  });

  it("recycles when recycle: true", async () => {
    let deleteSearch = "";

    const result = await runSeatSession({
      baseUrl: "http://gw",
      recycle: true,
      goal: { text: "wipe after" },
      timing,
      decide: scripted([{ kind: "done", reason: "ok" }]),
      sleep: async () => {},
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "GET /v1/sessions/sess-1/screenshot": () => ({
          status: 200,
          json: { image: "png-b64" },
        }),
        "DELETE /v1/sessions/sess-1": ({ search }) => {
          deleteSearch = search;
          return { status: 200, json: { ok: true, recycled: true } };
        },
      }),
    });

    assert.equal(result.success, true);
    assert.equal(deleteSearch, "?recycle=true");
  });

  it("fails closed when baseUrl is empty", async () => {
    const result = await runSeatSession({
      baseUrl: "  ",
      goal: { text: "nope" },
      timing,
      decide: scripted([{ kind: "done" }]),
    });
    assert.equal(result.success, false);
    assert.equal(result.stoppedReason, "error");
    assert.match(result.error ?? "", /baseUrl/);
  });

  it("leases with workspace fields and waits until ready before observe", async () => {
    const leaseBodies: unknown[] = [];
    let heartbeats = 0;
    let screenshotGets = 0;
    let beforeRan = false;

    const result = await runSeatSession({
      baseUrl: "http://gw",
      agentId: "agent-ws",
      jobId: "job-ws",
      workspaceId: "ws-1",
      workspaceAutoExport: true,
      seatWorkMaxBytes: 1048576,
      workspaceWaitTimeoutMs: 5_000,
      workspaceWaitPollMs: 10,
      goal: { text: "use workspace" },
      timing,
      decide: scripted([{ kind: "done", reason: "ok" }]),
      maxIterations: 2,
      sleep: async () => {},
      beforeLoop: async () => {
        beforeRan = true;
        return { success: true };
      },
      fetch: mockGateway({
        "POST /v1/sessions": ({ body }) => {
          leaseBodies.push(body);
          return {
            status: 200,
            json: leaseJson({
              workspace_id: "ws-1",
              workspace_status: "importing",
              seat_work_max_bytes: 268435456,
            }),
          };
        },
        "POST /v1/sessions/sess-1/heartbeat": () => {
          heartbeats += 1;
          return {
            status: 200,
            json: leaseJson({
              workspace_id: "ws-1",
              workspace_status: heartbeats >= 2 ? "ready" : "importing",
            }),
          };
        },
        "GET /v1/sessions/sess-1/screenshot": () => {
          screenshotGets += 1;
          return { status: 200, json: { image: "png-b64" } };
        },
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true, parked: true },
        }),
      }),
    });

    assert.equal(result.success, true);
    assert.equal(result.stoppedReason, "done");
    assert.deepEqual(leaseBodies[0], {
      agent_id: "agent-ws",
      job_id: "job-ws",
      ttl_sec: 600,
      workspace_id: "ws-1",
      workspace_auto_export: true,
      seat_work_max_bytes: 1048576,
    });
    assert.ok(heartbeats >= 2);
    assert.equal(beforeRan, true);
    assert.equal(screenshotGets, 1);
  });

  it("fails closed when workspace import fails", async () => {
    const result = await runSeatSession({
      baseUrl: "http://gw",
      workspaceId: "ws-1",
      workspaceWaitTimeoutMs: 1_000,
      workspaceWaitPollMs: 10,
      goal: { text: "import should fail" },
      timing,
      decide: scripted([{ kind: "done", reason: "ok" }]),
      sleep: async () => {},
      fetch: mockGateway({
        "POST /v1/sessions": () => ({
          status: 200,
          json: leaseJson({
            workspace_id: "ws-1",
            workspace_status: "importing",
          }),
        }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson({
            workspace_id: "ws-1",
            workspace_status: "failed",
          }),
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true, parked: true },
        }),
      }),
    });

    assert.equal(result.success, false);
    assert.equal(result.stoppedReason, "error");
    assert.match(result.error ?? "", /import failed/);
  });
});

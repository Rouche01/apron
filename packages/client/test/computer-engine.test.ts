import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { ComputerEngine } from "../src/computer-engine.js";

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

function leaseJson(sessionId = "sess-1") {
  return {
    session_id: sessionId,
    api_base: `http://gw/v1/sessions/${sessionId}`,
    vnc_url: "http://localhost:6081/vnc.html",
    expires_at: "2099-01-01T00:00:00Z",
  };
}

describe("ComputerEngine", () => {
  it("leases, screenshots, acts, and soft-parks on release", async () => {
    let leased = false;
    const fetchImpl = mockGateway({
      "GET /ready": () => ({ status: 200, json: { ok: true, free: 1 } }),
      "POST /v1/sessions": ({ body, headers }) => {
        assert.equal(headers.get("Authorization"), "Bearer secret");
        assert.equal(headers.get("X-Job-Id"), "job-1");
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "job-1",
          ttl_sec: 120,
        });
        leased = true;
        return { status: 200, json: leaseJson() };
      },
      "GET /v1/sessions/sess-1/screenshot": () => {
        assert.equal(leased, true);
        return { status: 200, json: { image: "base64png" } };
      },
      "POST /v1/sessions/sess-1/action": ({ body }) => {
        assert.deepEqual(body, { type: "key", text: "ctrl+l" });
        return { status: 200, json: { ok: true } };
      },
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        assert.equal(search, "");
        leased = false;
        return {
          status: 200,
          json: { ok: true, session_id: "sess-1", parked: true },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      token: "secret",
      agentId: "ce",
      fetch: fetchImpl,
    });

    assert.equal(await engine.healthCheck(), true);

    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "job-1", ttl_sec: 120 },
    });
    assert.equal(lease.success, true);
    assert.equal(engine.getSessionId(), "sess-1");
    assert.equal(engine.getVncUrl(), "http://localhost:6081/vnc.html");

    const shot = await engine.execute({ type: "screenshot", params: {} });
    assert.equal(shot.success, true);
    assert.equal(shot.data?.image, "base64png");

    const act = await engine.execute({
      type: "action",
      params: { action: { type: "key", text: "ctrl+l" } },
    });
    assert.equal(act.success, true);

    const rel = await engine.execute({ type: "release", params: {} });
    assert.equal(rel.success, true);
    assert.equal(rel.data?.parked, true);
    assert.equal(engine.getSessionId(), null);
    assert.equal(engine.getParkedSessionId(), "sess-1");
    assert.equal(engine.getVncUrl(), "http://localhost:6081/vnc.html");
    assert.equal(leased, false);
  });

  it("lists seats from GET /v1/seats", async () => {
    const fetchImpl = mockGateway({
      "GET /v1/seats": ({ headers }) => {
        assert.equal(headers.get("Authorization"), "Bearer secret");
        return {
          status: 200,
          json: {
            seats: [
              { id: "desk1", kind: "desktop", state: "free" },
              {
                id: "phone1",
                kind: "phone",
                state: "parked",
                session_id: "p-sess",
              },
            ],
            free: 1,
            leased: 0,
            parked: 1,
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      token: "secret",
      fetch: fetchImpl,
    });
    const result = await engine.listSeats();
    assert.equal(result.success, true);
    assert.equal(result.data?.free, 1);
    assert.equal(result.data?.parked, 1);
    const seats = result.data?.seats as Array<{ id: string }>;
    assert.equal(seats?.length, 2);
    assert.equal(seats?.[1]?.id, "phone1");
  });

  it("acquires a soft-parked session", async () => {
    let state: "free" | "leased" | "parked" = "free";
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => {
        state = "leased";
        return { status: 200, json: leaseJson() };
      },
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        if (search.includes("recycle=true")) {
          state = "free";
          return { status: 200, json: { ok: true, recycled: true } };
        }
        state = "parked";
        return {
          status: 200,
          json: { ok: true, session_id: "sess-1", parked: true },
        };
      },
      "POST /v1/sessions/sess-1/acquire": ({ body }) => {
        assert.equal(state, "parked");
        assert.equal((body as { ttl_sec?: number }).ttl_sec, 90);
        state = "leased";
        return { status: 200, json: leaseJson() };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });

    await engine.execute({ type: "lease", params: { job_id: "engage-1" } });
    await engine.execute({ type: "release", params: {} });
    assert.equal(engine.getParkedSessionId(), "sess-1");

    const acq = await engine.execute({
      type: "acquire",
      params: { ttl_sec: 90 },
    });
    assert.equal(acq.success, true);
    assert.equal(engine.getSessionId(), "sess-1");
    assert.equal(engine.getParkedSessionId(), null);
    assert.equal(state, "leased");
  });

  it("recycles with recycle=true query and clears parked state", async () => {
    let recycled = false;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        assert.match(search, /recycle=true/);
        recycled = true;
        return {
          status: 200,
          json: { ok: true, session_id: "sess-1", recycled: true },
        };
      },
    });

    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: {} });
    const result = await engine.execute({ type: "recycle", params: {} });
    assert.equal(result.success, true);
    assert.equal(result.data?.recycled, true);
    assert.equal(recycled, true);
    assert.equal(engine.getSessionId(), null);
    assert.equal(engine.getParkedSessionId(), null);
    assert.equal(engine.getVncUrl(), null);
  });

  it("recycles a parked session without an active lease", async () => {
    let sawRecycle = false;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        if (search.includes("recycle=true")) {
          sawRecycle = true;
          return { status: 200, json: { ok: true, recycled: true } };
        }
        return {
          status: 200,
          json: { ok: true, session_id: "sess-1", parked: true },
        };
      },
    });

    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: {} });
    await engine.execute({ type: "release", params: {} });
    const result = await engine.execute({ type: "recycle", params: {} });
    assert.equal(result.success, true);
    assert.equal(sawRecycle, true);
    assert.equal(engine.getParkedSessionId(), null);
  });

  it("teardown soft-parks an open session", async () => {
    let parked = false;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: leaseJson("s2"),
      }),
      "DELETE /v1/sessions/s2": ({ search }) => {
        assert.equal(search, "");
        parked = true;
        return {
          status: 200,
          json: { ok: true, session_id: "s2", parked: true },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw/",
      fetch: fetchImpl,
    });
    await engine.execute({ type: "lease", params: {} });
    await engine.teardown();
    assert.equal(parked, true);
    assert.equal(engine.getSessionId(), null);
    assert.equal(engine.getParkedSessionId(), "s2");
  });

  it("leases a phone seat with kind and surfaces seat_id / vnc_url", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "phone-job",
          ttl_sec: 600,
          kind: "phone",
        });
        return {
          status: 200,
          json: {
            ...leaseJson("phone-sess"),
            kind: "phone",
            seat_id: "phone-1",
            vnc_url: "http://localhost:8000/vnc.html?path=ws",
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });

    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "phone-job", kind: "phone" },
    });
    assert.equal(lease.success, true);
    assert.equal(lease.data?.kind, "phone");
    assert.equal(lease.data?.seat_id, "phone-1");
    assert.equal(engine.getKind(), "phone");
    assert.equal(engine.getSeatId(), "phone-1");
    assert.equal(
      engine.getVncUrl(),
      "http://localhost:8000/vnc.html?path=ws"
    );
  });

  it("omits kind on lease by default and treats the seat as desktop", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.equal(
          Object.prototype.hasOwnProperty.call(body as object, "kind"),
          false
        );
        return { status: 200, json: leaseJson() };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    const lease = await engine.execute({ type: "lease", params: {} });
    assert.equal(lease.success, true);
    assert.equal(engine.getKind(), "desktop");
    assert.equal(engine.getSeatId(), null);
  });

  it("does not invent phone kind when the gateway omits kind on the lease", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.equal((body as { kind?: string }).kind, "phone");
        return { status: 200, json: leaseJson() };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    const lease = await engine.execute({
      type: "lease",
      params: { kind: "phone" },
    });
    assert.equal(lease.success, true);
    assert.equal(engine.getKind(), null);
    assert.equal(engine.getSeatId(), null);
    assert.equal(lease.data?.kind, undefined);
  });

  it("forwards phone swipe / ref / launch action payloads unchanged", async () => {
    const seen: unknown[] = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: { ...leaseJson(), kind: "phone", seat_id: "phone-1" },
      }),
      "POST /v1/sessions/sess-1/action": ({ body }) => {
        seen.push(body);
        return { status: 200, json: { ok: true } };
      },
    });

    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: { kind: "phone" } });

    const swipe = {
      type: "swipe",
      x1: 540,
      y1: 1800,
      x2: 540,
      y2: 600,
      duration_ms: 350,
    };
    const tapRef = { type: "click", ref: "e12" };
    const launch = {
      type: "launch",
      package: "com.android.settings",
      uri: "android.settings.SETTINGS",
    };

    for (const action of [swipe, tapRef, launch]) {
      const result = await engine.execute({
        type: "action",
        params: { action },
      });
      assert.equal(result.success, true);
    }

    assert.deepEqual(seen, [swipe, tapRef, launch]);
  });

  it("maps observe to GET /observe with max_elements", async () => {
    let observedSearch = "";
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: { ...leaseJson(), kind: "phone", seat_id: "phone-1" },
      }),
      "GET /v1/sessions/sess-1/observe": ({ search }) => {
        observedSearch = search;
        return {
          status: 200,
          json: {
            ok: true,
            image: "base64png",
            elements: [
              {
                ref: "e1",
                text: "Settings",
                content_desc: "Settings",
                clickable: true,
              },
            ],
            element_count: 1,
            geometry: { width: 1080, height: 2400 },
          },
        };
      },
    });

    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: { kind: "phone" } });

    const result = await engine.execute({
      type: "observe",
      params: { max_elements: 50 },
    });
    assert.equal(result.success, true);
    assert.match(observedSearch, /max_elements=50/);
    assert.equal(result.data?.image, "base64png");
    assert.equal(result.data?.element_count, 1);
    assert.equal(
      (result.data?.elements as Array<{ ref?: string }>)?.[0]?.ref,
      "e1"
    );
    assert.deepEqual(result.data?.geometry, { width: 1080, height: 2400 });
  });

  it("surfaces a clear error when observe returns 404 on desktop", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "GET /v1/sessions/sess-1/observe": () => ({
        status: 404,
        json: { detail: "Not Found" },
      }),
    });

    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: {} });
    const result = await engine.execute({ type: "observe", params: {} });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /phone-only/);
  });

  it("returns failure when pool is full", async () => {
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({
        "POST /v1/sessions": () => ({
          status: 503,
          json: { detail: { error: "no free workers" } },
        }),
      }),
    });
    const result = await engine.execute({ type: "lease", params: {} });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /503/);
  });

  it("refuses screenshot without a lease", async () => {
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({}),
    });
    const result = await engine.execute({ type: "screenshot", params: {} });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /no leased session/);
  });

  it("leases with record_video=true and echoes the gateway flag", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "video-job",
          ttl_sec: 600,
          record_video: true,
        });
        return {
          status: 200,
          json: {
            ...leaseJson(),
            recording: false,
            record_video: true,
            kind: "desktop",
            seat_id: "desk1",
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });

    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "video-job", record_video: true },
    });
    assert.equal(lease.success, true);
    assert.equal(lease.data?.recording, false);
    assert.equal(lease.data?.record_video, true);
  });

  it("leases with record=true and posts utility search/run", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "util-job",
          ttl_sec: 600,
          record: true,
        });
        return {
          status: 200,
          json: { ...leaseJson(), recording: true, kind: "desktop", seat_id: "desk1" },
        };
      },
      "POST /v1/sessions/sess-1/utility": ({ body }) => {
        const b = body as { op?: string; query?: string; tool?: string; argv?: string[] };
        if (b.op === "search") {
          assert.equal(b.query, "pdf merge");
          return {
            status: 200,
            json: { ok: true, op: "search", result: { tools: [{ name: "pdf-merge" }] } },
          };
        }
        assert.equal(b.op, "run");
        assert.equal(b.tool, "kebab-case");
        assert.deepEqual(b.argv, ["Hello Apron"]);
        return {
          status: 200,
          json: {
            ok: true,
            op: "run",
            tool: "kebab-case",
            result: { result: "hello-apron" },
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });

    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "util-job", record: true },
    });
    assert.equal(lease.success, true);
    assert.equal(lease.data?.recording, true);

    const search = await engine.execute({
      type: "utility",
      params: { utility: { op: "search", query: "pdf merge" } },
    });
    assert.equal(search.success, true);
    assert.equal(search.data?.op, "search");

    const run = await engine.execute({
      type: "utility",
      params: {
        utility: { op: "run", tool: "kebab-case", argv: ["Hello Apron"] },
      },
    });
    assert.equal(run.success, true);
    assert.equal(run.data?.ok, true);
  });

  it("surfaces utility 404 when tools are disabled", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/utility": () => ({
        status: 404,
        json: { detail: "utilities disabled" },
      }),
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    await engine.execute({ type: "lease", params: {} });
    const result = await engine.execute({
      type: "utility",
      params: { utility: { op: "search", query: "x" } },
    });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /404/);
    assert.match(result.error ?? "", /utilities disabled/);
  });

  it("rejects utility without params.utility.op", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
    });
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    await engine.execute({ type: "lease", params: {} });
    const result = await engine.execute({
      type: "utility",
      params: {},
    });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /params\.utility/);
  });

  it("passes workspace lease fields and surfaces status getters", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "ws-job",
          ttl_sec: 600,
          workspace_id: "ws-1",
          workspace_auto_export: true,
          seat_work_max_bytes: 1048576,
        });
        return {
          status: 200,
          json: {
            ...leaseJson(),
            kind: "desktop",
            seat_id: "desk1",
            workspace_id: "ws-1",
            workspace_status: "importing",
            seat_work_max_bytes: 268435456,
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });
    const lease = await engine.execute({
      type: "lease",
      params: {
        job_id: "ws-job",
        workspace_id: "ws-1",
        workspace_auto_export: true,
        seat_work_max_bytes: 1048576,
      },
    });
    assert.equal(lease.success, true);
    assert.equal(lease.data?.workspace_id, "ws-1");
    assert.equal(lease.data?.workspace_status, "importing");
    assert.equal(engine.getWorkspaceId(), "ws-1");
    assert.equal(engine.getWorkspaceStatus(), "importing");
    assert.equal(engine.getSeatWorkMaxBytes(), 268435456);
  });

  it("passes preserve_state and surfaces seat_state fields", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "ps-job",
          ttl_sec: 600,
          workspace_id: "ws-1",
          preserve_state: true,
        });
        return {
          status: 200,
          json: {
            ...leaseJson(),
            kind: "desktop",
            seat_id: "desk1",
            workspace_id: "ws-1",
            workspace_status: "ready",
            preserve_state: true,
            seat_state_status: "ready",
          },
        };
      },
    });
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });
    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "ps-job", workspace_id: "ws-1", preserve_state: true },
    });
    assert.equal(lease.success, true);
    assert.equal(lease.data?.preserve_state, true);
    assert.equal(lease.data?.seat_state_status, "ready");
  });

  it("wait_workspace polls until ready", async () => {
    let beats = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: {
          ...leaseJson(),
          workspace_id: "ws-1",
          workspace_status: "importing",
        },
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        beats += 1;
        return {
          status: 200,
          json: {
            ...leaseJson(),
            workspace_id: "ws-1",
            workspace_status: beats >= 2 ? "ready" : "importing",
          },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    await engine.execute({
      type: "lease",
      params: { workspace_id: "ws-1" },
    });
    const waited = await engine.execute({
      type: "wait_workspace",
      params: { timeout_ms: 5_000, poll_ms: 10 },
    });
    assert.equal(waited.success, true);
    assert.equal(waited.data?.workspace_status, "ready");
    assert.equal(engine.getWorkspaceStatus(), "ready");
    assert.ok(beats >= 2);
  });

  it("wait_workspace fails when import failed", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: {
          ...leaseJson(),
          workspace_id: "ws-1",
          workspace_status: "importing",
        },
      }),
      "POST /v1/sessions/sess-1/heartbeat": () => ({
        status: 200,
        json: {
          ...leaseJson(),
          workspace_id: "ws-1",
          workspace_status: "failed",
        },
      }),
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    await engine.execute({
      type: "lease",
      params: { workspace_id: "ws-1" },
    });
    const waited = await engine.execute({
      type: "wait_workspace",
      params: { timeout_ms: 1_000, poll_ms: 10 },
    });
    assert.equal(waited.success, false);
    assert.match(waited.error ?? "", /import failed/);
  });

  it("exports and imports session workspaces", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/workspace/export": ({ body }) => {
        assert.deepEqual(body, { label: "snap" });
        return {
          status: 200,
          json: {
            ok: true,
            workspace: { id: "ws-new", label: "snap" },
            exported_files: 2,
          },
        };
      },
      "POST /v1/sessions/sess-1/workspace/import": ({ body }) => {
        assert.deepEqual(body, { workspace_id: "ws-new", replace: false });
        return {
          status: 200,
          json: { ok: true, workspace_id: "ws-new", import: { files: 2 } },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: fetchImpl,
    });
    await engine.execute({ type: "lease", params: {} });

    const exported = await engine.execute({
      type: "workspace_export",
      params: { label: "snap" },
    });
    assert.equal(exported.success, true);
    assert.equal(
      (exported.data?.workspace as { id?: string })?.id,
      "ws-new"
    );

    const imported = await engine.execute({
      type: "workspace_import",
      params: { workspace_id: "ws-new", replace: false },
    });
    assert.equal(imported.success, true);
    assert.equal(imported.data?.workspace_id, "ws-new");
  });

  it("creates lists and deletes workspaces via helpers", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/workspaces": ({ body }) => {
        assert.deepEqual(body, { label: "demo" });
        return {
          status: 200,
          json: { id: "ws-a", label: "demo", artifact_count: 0 },
        };
      },
      "GET /v1/workspaces": () => ({
        status: 200,
        json: {
          workspaces: [{ id: "ws-a", label: "demo" }],
        },
      }),
      "GET /v1/workspaces/ws-a": () => ({
        status: 200,
        json: { id: "ws-a", label: "demo", used_bytes: 0 },
      }),
      "POST /v1/workspaces/ws-a/fork": ({ body }) => {
        assert.deepEqual(body, { label: "forked" });
        return {
          status: 200,
          json: { id: "ws-b", label: "forked" },
        };
      },
      "DELETE /v1/workspaces/ws-b": () => ({
        status: 200,
        json: { ok: true, id: "ws-b" },
      }),
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      token: "secret",
      fetch: fetchImpl,
    });

    const created = await engine.createWorkspace({ label: "demo" });
    assert.equal(created.success, true);
    assert.equal(created.data?.id, "ws-a");

    const listed = await engine.listWorkspaces();
    assert.equal(listed.success, true);
    const rows = listed.data?.workspaces as Array<{ id: string }>;
    assert.equal(rows?.[0]?.id, "ws-a");

    const got = await engine.getWorkspace("ws-a");
    assert.equal(got.success, true);
    assert.equal(got.data?.id, "ws-a");

    const forked = await engine.forkWorkspace("ws-a", { label: "forked" });
    assert.equal(forked.success, true);
    assert.equal(forked.data?.id, "ws-b");

    const deleted = await engine.deleteWorkspace("ws-b");
    assert.equal(deleted.success, true);
    assert.equal(deleted.data?.ok, true);
  });

  it("forwards seat_id in the lease body", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.deepEqual(body, {
          agent_id: "ce",
          job_id: "pin-job",
          ttl_sec: 600,
          kind: "phone",
          seat_id: "phone-1",
        });
        return {
          status: 200,
          json: { ...leaseJson("phone-sess"), kind: "phone", seat_id: "phone-1" },
        };
      },
    });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      agentId: "ce",
      fetch: fetchImpl,
    });
    const lease = await engine.execute({
      type: "lease",
      params: { job_id: "pin-job", kind: "phone", seat_id: "phone-1" },
    });
    assert.equal(lease.success, true);
    assert.equal(engine.getSeatId(), "phone-1");
  });

  it("omits seat_id from the lease body when not provided", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        assert.equal(
          Object.prototype.hasOwnProperty.call(body as object, "seat_id"),
          false
        );
        return { status: 200, json: leaseJson() };
      },
    });
    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    const lease = await engine.execute({ type: "lease", params: {} });
    assert.equal(lease.success, true);
  });

  it("maps 429 rate_limited and Retry-After onto the result", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 429,
        headers: { "Retry-After": "7" },
        json: {
          detail: {
            error: "rate limit exceeded",
            code: "rate_limited",
            limit: 60,
          },
        },
      }),
    });
    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    const result = await engine.execute({ type: "lease", params: {} });
    assert.equal(result.success, false);
    assert.equal(result.status, 429);
    assert.equal(result.code, "rate_limited");
    assert.equal(result.retryAfter, "7");
    // Backwards-compatible error string still carries status + detail.
    assert.match(result.error ?? "", /429/);
    assert.match(result.error ?? "", /rate limit exceeded/);
  });

  it("maps 409 workspace_not_ready code from the action response", async () => {
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({
        status: 200,
        json: {
          ...leaseJson(),
          workspace_id: "ws-1",
          workspace_status: "importing",
        },
      }),
      "POST /v1/sessions/sess-1/action": () => ({
        status: 409,
        json: {
          detail: {
            ok: false,
            error: "workspace import still in progress",
            code: "workspace_not_ready",
            workspace_status: "importing",
          },
        },
      }),
    });
    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    await engine.execute({ type: "lease", params: { workspace_id: "ws-1" } });
    const result = await engine.execute({
      type: "action",
      params: { action: { type: "key", text: "ctrl+l" } },
    });
    assert.equal(result.success, false);
    assert.equal(result.status, 409);
    assert.equal(result.code, "workspace_not_ready");
    assert.equal(result.retryAfter, undefined);
    assert.match(result.error ?? "", /workspace import still in progress/);
  });

  it("times out a request via timeoutMs", async () => {
    const hangingFetch: typeof fetch = (_input, init) =>
      new Promise((_resolve, reject) => {
        const signal = init?.signal;
        if (signal?.aborted) {
          reject(signal.reason);
          return;
        }
        signal?.addEventListener("abort", () => reject(signal.reason));
      });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      timeoutMs: 10,
      fetch: hangingFetch,
    });
    const result = await engine.execute({ type: "lease", params: {} });
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /timed out after 10ms/);
  });

  it("aborts a request via the engine AbortSignal", async () => {
    const controller = new AbortController();
    let sawSignal = false;
    const hangingFetch: typeof fetch = (_input, init) =>
      new Promise((_resolve, reject) => {
        sawSignal = init?.signal != null;
        const signal = init?.signal;
        if (signal?.aborted) {
          reject(signal.reason);
          return;
        }
        signal?.addEventListener("abort", () => reject(signal.reason));
      });

    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      signal: controller.signal,
      fetch: hangingFetch,
    });
    const pending = engine.execute({ type: "lease", params: {} });
    controller.abort(new Error("caller cancelled"));
    const result = await pending;
    assert.equal(sawSignal, true);
    assert.equal(result.success, false);
    assert.match(result.error ?? "", /caller cancelled/);
  });

  it("does not attach an AbortSignal when no timeout or signal is configured", async () => {
    let sawSignal: boolean | undefined;
    const fetchImpl: typeof fetch = async (_input, init) => {
      sawSignal = init?.signal != null;
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };
    const engine = new ComputerEngine({ baseUrl: "http://gw", fetch: fetchImpl });
    assert.equal(await engine.healthCheck(), true);
    assert.equal(sawSignal, false);
  });
});

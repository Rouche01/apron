import assert from "node:assert/strict";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { afterEach, describe, it } from "node:test";
import type { ComputerResult } from "@useapron/client";
import {
  DEFAULT_PARK_ON_EXIT_TIMEOUT_MS,
  MAX_PARK_ON_EXIT_TIMEOUT_MS,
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

function leaseJson(sessionId = "sess-1") {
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
  };
}

function leaseData(
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return { ...leaseJson("fake-sess"), ...overrides };
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitFor(
  predicate: () => boolean,
  timeoutMs = 500
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await delay(2);
  }
  if (!predicate()) {
    throw new Error(`condition not met within ${timeoutMs}ms`);
  }
}

function makeFakeEngine(
  handlers: {
    lease?: () => ComputerResult | Promise<ComputerResult>;
    heartbeat?: () => ComputerResult | Promise<ComputerResult>;
    release?: () => ComputerResult | Promise<ComputerResult>;
    acquire?: () => ComputerResult | Promise<ComputerResult>;
    recycle?: () => ComputerResult | Promise<ComputerResult>;
  } = {}
): StickySessionEngine {
  return {
    execute(action) {
      switch (action.type) {
        case "lease":
          return Promise.resolve(
            handlers.lease
              ? handlers.lease()
              : { success: true, data: leaseData() }
          );
        case "heartbeat":
          return Promise.resolve(
            handlers.heartbeat
              ? handlers.heartbeat()
              : {
                  success: true,
                  data: {
                    session_id: "fake-sess",
                    expires_at: "2099-01-01T00:00:00Z",
                  },
                }
          );
        case "release":
          return Promise.resolve(
            handlers.release
              ? handlers.release()
              : {
                  success: true,
                  data: {
                    ok: true,
                    parked: true,
                    session_id: "fake-sess",
                    vnc_url: "http://localhost:6081/vnc.html",
                  },
                }
          );
        case "acquire":
          return Promise.resolve(
            handlers.acquire
              ? handlers.acquire()
              : { success: true, data: leaseData() }
          );
        case "recycle":
          return Promise.resolve(
            handlers.recycle
              ? handlers.recycle()
              : {
                  success: true,
                  data: {
                    ok: true,
                    recycled: true,
                    session_id: "fake-sess",
                  },
                }
          );
        default:
          return Promise.resolve({
            success: false,
            error: `unexpected action ${action.type}`,
          });
      }
    },
  };
}

describe("StickySession", () => {
  const tempDirs: string[] = [];

  function tempStateDir(): string {
    const dir = mkdtempSync(join(tmpdir(), "apron-mcp-session-"));
    tempDirs.push(dir);
    return dir;
  }

  afterEach(() => {
    for (const dir of tempDirs.splice(0)) {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("auto-heartbeats while leased and stops on park, recycle, and exit", async () => {
    const stateDir = tempStateDir();
    let heartbeats = 0;
    let parked = false;
    let recycled = false;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeats += 1;
        return { status: 200, json: leaseJson() };
      },
      "DELETE /v1/sessions/sess-1": ({ search }) => {
        if (search.includes("recycle=true")) {
          recycled = true;
          return {
            status: 200,
            json: { ok: true, session_id: "sess-1", recycled: true },
          };
        }
        parked = true;
        return {
          status: 200,
          json: { ok: true, session_id: "sess-1", parked: true },
        };
      },
      "POST /v1/sessions/sess-1/acquire": () => ({
        status: 200,
        json: leaseJson(),
      }),
    });

    const session = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 5,
      heartbeatFloorMs: 1,
      fetch: fetchImpl,
      log: () => {},
    });

    const lease = await session.lease();
    assert.equal(lease.success, true);
    assert.equal(session.getActiveSessionId(), "sess-1");
    await waitFor(() => heartbeats >= 1);

    const parkedResult = await session.park();
    assert.equal(parkedResult.success, true);
    assert.equal(parked, true);
    assert.equal(session.getActiveSessionId(), null);
    assert.equal(session.getParkedSessionId(), "sess-1");
    const afterPark = heartbeats;
    await delay(30);
    assert.equal(heartbeats, afterPark);

    const acquired = await session.acquire();
    assert.equal(acquired.success, true);
    assert.equal(session.getActiveSessionId(), "sess-1");
    await waitFor(() => heartbeats > afterPark);

    const recycledResult = await session.recycle();
    assert.equal(recycledResult.success, true);
    assert.equal(recycled, true);
    assert.equal(session.getActiveSessionId(), null);
    assert.equal(session.getParkedSessionId(), null);
    const afterRecycle = heartbeats;
    await delay(30);
    assert.equal(heartbeats, afterRecycle);
    assert.equal(existsSync(session.getStateFilePath()), false);

    // Park-on-exit also stops the timer.
    const exitFetch = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson("sess-exit") }),
      "POST /v1/sessions/sess-exit/heartbeat": () => {
        heartbeats += 1;
        return { status: 200, json: leaseJson("sess-exit") };
      },
      "DELETE /v1/sessions/sess-exit": () => ({
        status: 200,
        json: { ok: true, session_id: "sess-exit", parked: true },
      }),
    });
    const exitSession = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 5,
      heartbeatFloorMs: 1,
      fetch: exitFetch,
      log: () => {},
    });
    await exitSession.lease();
    await waitFor(() => heartbeats > afterRecycle);
    const exitResult = await exitSession.parkOnExit(100);
    assert.equal(exitResult.parked, true);
    assert.equal(exitResult.timedOut, false);
    assert.equal(exitSession.getActiveSessionId(), null);
    const afterExit = heartbeats;
    await delay(30);
    assert.equal(heartbeats, afterExit);
  });

  it("refuses a second lease while one is active", async () => {
    let leaseCalls = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => {
        leaseCalls += 1;
        return { status: 200, json: leaseJson() };
      },
    });
    const session = new StickySession({
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    assert.equal((await session.lease()).success, true);
    const second = await session.lease();
    assert.equal(second.success, false);
    assert.match(second.error ?? "", /already leased/);
    assert.equal(leaseCalls, 1);
    session.stopHeartbeat();
  });

  it("logs heartbeat failures without throwing or leaking the token", async () => {
    const stateDir = tempStateDir();
    const logs: string[] = [];
    let heartbeats = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeats += 1;
        return { status: 500, json: { detail: "gateway hiccup" } };
      },
    });
    const session = new StickySession({
      gatewayUrl: "http://gw",
      token: "super-secret-token",
      agentId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 5,
      heartbeatFloorMs: 1,
      fetch: fetchImpl,
      log: (message) => logs.push(message),
    });

    const lease = await session.lease();
    assert.equal(lease.success, true);
    await waitFor(() => logs.some((line) => /heartbeat failed/.test(line)));
    assert.ok(heartbeats >= 1);
    assert.ok(logs.every((line) => !line.includes("super-secret-token")));
    assert.equal(session.getActiveSessionId(), "sess-1");
    session.stopHeartbeat();
  });

  it("disables auto-heartbeat via option and APRON_AUTO_HEARTBEAT=0", async () => {
    const stateDir = tempStateDir();
    let heartbeats = 0;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
      "POST /v1/sessions/sess-1/heartbeat": () => {
        heartbeats += 1;
        return { status: 200, json: leaseJson() };
      },
    });

    const optionSession = new StickySession({
      gatewayUrl: "http://gw",
      stateDir,
      autoHeartbeat: false,
      heartbeatIntervalMs: 5,
      fetch: fetchImpl,
      log: () => {},
    });
    assert.equal(optionSession.isAutoHeartbeatEnabled(), false);
    await optionSession.lease();
    await delay(30);
    assert.equal(heartbeats, 0);
    optionSession.stopHeartbeat();

    const previous = process.env.APRON_AUTO_HEARTBEAT;
    process.env.APRON_AUTO_HEARTBEAT = "0";
    try {
      const envSession = new StickySession({
        gatewayUrl: "http://gw",
        stateDir: tempStateDir(),
        heartbeatIntervalMs: 5,
        fetch: fetchImpl,
        log: () => {},
      });
      assert.equal(envSession.isAutoHeartbeatEnabled(), false);
      await envSession.lease();
      await delay(30);
      assert.equal(heartbeats, 0);
      envSession.stopHeartbeat();
    } finally {
      if (previous === undefined) {
        delete process.env.APRON_AUTO_HEARTBEAT;
      } else {
        process.env.APRON_AUTO_HEARTBEAT = previous;
      }
    }
  });

  it("persists the parked session, resumes with acquire, and clears on recycle", async () => {
    const stateDir = tempStateDir();
    const acquireRequests: Array<{
      path: string;
      body: Record<string, unknown>;
    }> = [];
    let recycled = false;
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ headers }) => {
        assert.equal(headers.get("Authorization"), "Bearer super-secret-token");
        return { status: 200, json: leaseJson("sess-abc") };
      },
      "DELETE /v1/sessions/sess-abc": ({ search }) => {
        if (search.includes("recycle=true")) {
          recycled = true;
          return {
            status: 200,
            json: { ok: true, session_id: "sess-abc", recycled: true },
          };
        }
        return {
          status: 200,
          json: { ok: true, session_id: "sess-abc", parked: true },
        };
      },
      "POST /v1/sessions/sess-abc/acquire": ({ path, body }) => {
        acquireRequests.push({
          path,
          body: body as Record<string, unknown>,
        });
        return { status: 200, json: leaseJson("sess-abc") };
      },
    });

    const first = new StickySession({
      gatewayUrl: "http://gw",
      token: "super-secret-token",
      agentId: "agent-1",
      jobId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
      now: () => Date.parse("2026-01-02T03:04:05Z"),
    });
    assert.equal((await first.lease()).success, true);
    assert.equal((await first.park()).success, true);

    const file = first.getStateFilePath();
    assert.equal(existsSync(file), true);
    assert.deepEqual(readdirSync(stateDir), [basename(file)]);
    const rawText = readFileSync(file, "utf8");
    const raw = JSON.parse(rawText) as Record<string, unknown>;
    assert.equal(raw.version, 1);
    assert.equal(raw.parked_session_id, "sess-abc");
    assert.equal(raw.gateway_url, "http://gw");
    assert.equal(raw.job_id, "agent-1");
    assert.equal(raw.agent_id, "agent-1");
    assert.equal(raw.kind, "desktop");
    assert.equal(raw.seat_id, "desk1");
    assert.equal(raw.updated_at, "2026-01-02T03:04:05.000Z");
    assert.equal(rawText.includes("super-secret-token"), false);
    if (process.platform !== "win32") {
      assert.equal(statSync(file).mode & 0o777, 0o600);
    }

    // Fresh process: read persisted parked id and acquire it.
    const second = new StickySession({
      gatewayUrl: "http://gw",
      token: "super-secret-token",
      agentId: "agent-1",
      jobId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    assert.equal(second.getStateFilePath(), file);
    assert.equal(second.getParkedSessionId(), "sess-abc");
    const acquired = await second.acquire();
    assert.equal(acquired.success, true);
    assert.equal(second.getActiveSessionId(), "sess-abc");
    assert.equal(second.getParkedSessionId(), null);
    assert.equal(acquireRequests.length, 1);
    assert.equal(acquireRequests[0]?.path, "/v1/sessions/sess-abc/acquire");
    assert.equal(acquireRequests[0]?.body.agent_id, "agent-1");

    const recycledResult = await second.recycle();
    assert.equal(recycledResult.success, true);
    assert.equal(recycled, true);
    assert.equal(existsSync(file), false);
    assert.equal(second.getParkedSessionId(), null);
  });

  it("uses a random per-process job_id by default and isolates processes", async () => {
    const stateDir = tempStateDir();
    const leaseBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        leaseBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson(`sess-${leaseBodies.length}`),
        };
      },
      "DELETE /v1/sessions/sess-1": () => ({
        status: 200,
        json: { ok: true, session_id: "sess-1", parked: true },
      }),
    });

    const first = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    assert.equal((await first.lease()).success, true);
    assert.equal((await first.park()).success, true);
    // Per-process ids are not persisted, so no shared state file is written.
    assert.equal(existsSync(first.getStateFilePath()), false);
    assert.deepEqual(readdirSync(stateDir), []);

    // A fresh process gets its own id — no cross-conversation reattach/state.
    const second = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    assert.equal(second.getParkedSessionId(), null);
    assert.equal((await second.lease()).success, true);
    second.stopHeartbeat();

    const firstJob = String(leaseBodies[0]?.job_id);
    const secondJob = String(leaseBodies[1]?.job_id);
    assert.match(firstJob, /^mcp-[0-9a-f]{16}$/);
    assert.match(secondJob, /^mcp-[0-9a-f]{16}$/);
    assert.notEqual(firstJob, secondJob);
    assert.equal(leaseBodies[0]?.agent_id, "agent-1");
    assert.equal(leaseBodies[0]?.ttl_sec, 600);
  });

  it("supports an explicit stable job_id across restarts (option, env, or tool arg)", async () => {
    const stateDir = tempStateDir();
    const leaseBodies: Array<Record<string, unknown>> = [];
    const fetchImpl = mockGateway({
      "POST /v1/sessions": ({ body }) => {
        leaseBodies.push(body as Record<string, unknown>);
        return {
          status: 200,
          json: leaseJson(`sess-${leaseBodies.length}`),
        };
      },
    });

    const first = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      jobId: "stable-job",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    await first.lease();
    first.stopHeartbeat();
    assert.equal(leaseBodies[0]?.job_id, "stable-job");

    const second = new StickySession({
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      jobId: "stable-job",
      stateDir,
      heartbeatIntervalMs: 60_000,
      fetch: fetchImpl,
      log: () => {},
    });
    await second.lease({ jobId: "explicit-job" });
    second.stopHeartbeat();
    assert.equal(leaseBodies[1]?.job_id, "explicit-job");

    const previous = process.env.APRON_JOB_ID;
    process.env.APRON_JOB_ID = "env-job";
    try {
      const third = new StickySession({
        gatewayUrl: "http://gw",
        agentId: "agent-1",
        stateDir: tempStateDir(),
        heartbeatIntervalMs: 60_000,
        fetch: fetchImpl,
        log: () => {},
      });
      await third.lease();
      third.stopHeartbeat();
      assert.equal(leaseBodies[2]?.job_id, "env-job");
    } finally {
      if (previous === undefined) delete process.env.APRON_JOB_ID;
      else process.env.APRON_JOB_ID = previous;
    }
  });

  it("applies APRON_ON_EXIT: park (default), recycle, none; phone always recycles", async () => {
    const makeEngine = (kind: "desktop" | "phone"): {
      engine: StickySessionEngine;
      calls: string[];
    } => {
      const calls: string[] = [];
      const engine: StickySessionEngine = {
        execute(action) {
          if (action.type === "lease") {
            return Promise.resolve({
              success: true,
              data: leaseData({ session_id: `${kind}-sess`, kind }),
            });
          }
          calls.push(action.type);
          if (action.type === "recycle") {
            return Promise.resolve({
              success: true,
              data: { ok: true, session_id: `${kind}-sess`, recycled: true },
            });
          }
          if (action.type === "release") {
            return Promise.resolve({
              success: true,
              data: { ok: true, session_id: `${kind}-sess`, parked: true },
            });
          }
          return Promise.resolve({ success: true, data: {} });
        },
      };
      return { engine, calls };
    };

    // Default policy parks a desktop seat.
    const parkCase = makeEngine("desktop");
    const parkSession = new StickySession({
      engine: parkCase.engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    await parkSession.lease();
    const parked = await parkSession.releaseOnExit(200);
    assert.equal(parked.policy, "park");
    assert.equal(parked.action, "park");
    assert.equal(parked.released, true);
    assert.deepEqual(parkCase.calls, ["release"]);
    assert.equal(parkSession.getParkedSessionId(), "desktop-sess");

    // Recycle policy recycles a desktop seat and frees it.
    const recycleCase = makeEngine("desktop");
    const recycleSession = new StickySession({
      engine: recycleCase.engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      onExitPolicy: "recycle",
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    await recycleSession.lease();
    const recycled = await recycleSession.releaseOnExit(200);
    assert.equal(recycled.action, "recycle");
    assert.equal(recycled.released, true);
    assert.deepEqual(recycleCase.calls, ["recycle"]);
    assert.equal(recycleSession.getActiveSessionId(), null);
    assert.equal(recycleSession.getParkedSessionId(), null);

    // none is a true no-op for desktop.
    const noneCase = makeEngine("desktop");
    const noneSession = new StickySession({
      engine: noneCase.engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      onExitPolicy: "none",
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    await noneSession.lease();
    const noneResult = await noneSession.releaseOnExit(200);
    assert.equal(noneResult.action, "none");
    assert.equal(noneResult.released, false);
    assert.deepEqual(noneCase.calls, []);
    assert.equal(noneSession.getActiveSessionId(), "desktop-sess");
    noneSession.stopHeartbeat();

    // Phone seats always recycle, even when the policy is none.
    const phoneCase = makeEngine("phone");
    const phoneSession = new StickySession({
      engine: phoneCase.engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      onExitPolicy: "none",
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    await phoneSession.lease({ kind: "phone" });
    const phoneResult = await phoneSession.releaseOnExit(200);
    assert.equal(phoneResult.policy, "none");
    assert.equal(phoneResult.action, "recycle");
    assert.equal(phoneResult.released, true);
    assert.deepEqual(phoneCase.calls, ["recycle"]);
  });

  it("parses APRON_ON_EXIT and defaults to park", () => {
    const previous = process.env.APRON_ON_EXIT;
    try {
      delete process.env.APRON_ON_EXIT;
      const def = new StickySession({
        engine: makeFakeEngine(),
        gatewayUrl: "http://gw",
        stateDir: tempStateDir(),
        log: () => {},
      });
      assert.equal(def.getOnExitPolicy(), "park");

      process.env.APRON_ON_EXIT = "recycle";
      const envRecycle = new StickySession({
        engine: makeFakeEngine(),
        gatewayUrl: "http://gw",
        stateDir: tempStateDir(),
        log: () => {},
      });
      assert.equal(envRecycle.getOnExitPolicy(), "recycle");

      process.env.APRON_ON_EXIT = "nonsense";
      const fallback = new StickySession({
        engine: makeFakeEngine(),
        gatewayUrl: "http://gw",
        stateDir: tempStateDir(),
        log: () => {},
      });
      assert.equal(fallback.getOnExitPolicy(), "park");
      fallback.stopHeartbeat();
      envRecycle.stopHeartbeat();
      def.stopHeartbeat();
    } finally {
      if (previous === undefined) delete process.env.APRON_ON_EXIT;
      else process.env.APRON_ON_EXIT = previous;
    }
  });

  it("parkOnExit resolves within the bound when park hangs and does not mutate late", async () => {
    const stateDir = tempStateDir();
    const logs: string[] = [];
    let heartbeats = 0;
    const engine: StickySessionEngine = {
      execute(action) {
        if (action.type === "lease") {
          return Promise.resolve({
            success: true,
            data: leaseData({ session_id: "hang-sess" }),
          });
        }
        if (action.type === "heartbeat") {
          heartbeats += 1;
          return Promise.resolve({
            success: true,
            data: {
              session_id: "hang-sess",
              expires_at: "2099-01-01T00:00:00Z",
            },
          });
        }
        if (action.type === "release") {
          return new Promise<ComputerResult>(() => {});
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
      stateDir,
      heartbeatIntervalMs: 5,
      log: (message) => logs.push(message),
    });
    await session.lease();
    await waitFor(() => heartbeats >= 1);
    const before = heartbeats;
    const started = Date.now();
    const result = await session.parkOnExit(40);
    const elapsed = Date.now() - started;
    assert.equal(result.parked, false);
    assert.equal(result.timedOut, true);
    assert.ok(elapsed < 1_000, `expected bounded exit, took ${elapsed}ms`);
    assert.ok(logs.some((line) => /timed out/.test(line)));
    assert.equal(existsSync(session.getStateFilePath()), false);
    await delay(30);
    assert.equal(heartbeats, before);

    assert.equal(DEFAULT_PARK_ON_EXIT_TIMEOUT_MS, 2_000);
    assert.equal(MAX_PARK_ON_EXIT_TIMEOUT_MS, 2_000);
    assert.equal(session.getActiveSessionId(), "hang-sess");
  });

  it("parkOnExit reports park failure without hanging or writing parked state", async () => {
    const stateDir = tempStateDir();
    const logs: string[] = [];
    const engine = makeFakeEngine({
      release: () => ({ success: false, error: "gateway unreachable" }),
    });
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      stateDir,
      heartbeatIntervalMs: 60_000,
      log: (message) => logs.push(message),
    });
    await session.lease();
    const started = Date.now();
    const result = await session.parkOnExit();
    assert.equal(result.parked, false);
    assert.equal(result.timedOut, false);
    assert.equal(result.error, "gateway unreachable");
    assert.ok(Date.now() - started < 1_000);
    assert.ok(logs.some((line) => /park-on-exit failed/.test(line)));
    assert.equal(existsSync(session.getStateFilePath()), false);
    assert.equal(session.getActiveSessionId(), "fake-sess");
  });

  it("parkOnExit parks successfully and persists the parked id for an explicit stable job id", async () => {
    const stateDir = tempStateDir();
    const engine = makeFakeEngine();
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      agentId: "agent-1",
      jobId: "agent-1",
      stateDir,
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    await session.lease();
    const result = await session.parkOnExit(200);
    assert.equal(result.parked, true);
    assert.equal(result.timedOut, false);
    assert.equal(session.getActiveSessionId(), null);
    assert.equal(session.getParkedSessionId(), "fake-sess");
    const raw = JSON.parse(
      readFileSync(session.getStateFilePath(), "utf8")
    ) as Record<string, unknown>;
    assert.equal(raw.parked_session_id, "fake-sess");
    assert.equal(raw.kind, "desktop");
  });

  it("forwards preserve_state and surfaces seat_state_status", async () => {
    const seen: Record<string, unknown>[] = [];
    const engine: StickySessionEngine = {
      execute(action) {
        if (action.type === "lease") {
          seen.push(action.params as Record<string, unknown>);
          return Promise.resolve({
            success: true,
            data: leaseData({
              preserve_state: true,
              seat_state_status: "ready",
              workspace_id: "ws-1",
              workspace_status: "ready",
            }),
          });
        }
        return Promise.resolve({ success: false, error: `unexpected ${action.type}` });
      },
    };
    const session = new StickySession({
      engine,
      gatewayUrl: "http://gw",
      stateDir: tempStateDir(),
      heartbeatIntervalMs: 60_000,
      log: () => {},
    });
    const result = await session.lease({
      workspaceId: "ws-1",
      preserveState: true,
    });
    assert.equal(result.success, true);
    assert.equal(seen[0]?.preserve_state, true);
    const status = session.getStatus();
    assert.equal(status.preserve_state, true);
    assert.equal(status.seat_state_status, "ready");
  });

  it("honors APRON_STATE_DIR for persisted parked state", async () => {
    const envDir = tempStateDir();
    const previous = process.env.APRON_STATE_DIR;
    process.env.APRON_STATE_DIR = envDir;
    try {
      const session = new StickySession({
        engine: makeFakeEngine(),
        gatewayUrl: "http://gw",
        agentId: "agent-1",
        jobId: "agent-1",
        heartbeatIntervalMs: 60_000,
        log: () => {},
      });
      assert.ok(session.getStateFilePath().startsWith(envDir));
      await session.lease();
      await session.park();
      assert.equal(existsSync(session.getStateFilePath()), true);
    } finally {
      if (previous === undefined) {
        delete process.env.APRON_STATE_DIR;
      } else {
        process.env.APRON_STATE_DIR = previous;
      }
    }
  });
});

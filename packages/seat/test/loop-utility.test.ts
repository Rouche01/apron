import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { ComputerEngine } from "@useapron/client";
import { runSeatPolicyLoop } from "../src/loop.js";
import { utilityFingerprint } from "../src/stuck.js";
import { defaultSeatTiming } from "../src/timing.js";
import type { SeatDecision, SeatObservation } from "../src/types.js";

type RouteHandler = (req: {
  method: string;
  path: string;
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
    const result = handler({ method, path: url.pathname, body });
    return new Response(
      result.json !== undefined ? JSON.stringify(result.json) : null,
      {
        status: result.status,
        headers: { "Content-Type": "application/json" },
      }
    );
  };
}

function leaseJson() {
  return {
    session_id: "sess-1",
    api_base: "http://gw/v1/sessions/sess-1",
    vnc_url: "http://localhost:6080/vnc.html",
    expires_at: "2099-01-01T00:00:00Z",
  };
}

const OBS: SeatObservation = {
  imageBase64: "aaa",
  at: "2020-01-01T00:00:00Z",
};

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

describe("runSeatPolicyLoop utility", () => {
  it("executes utility decisions without settle or hasActed screen streak", async () => {
    const utilityBodies: unknown[] = [];
    let settleCalls = 0;
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/utility": ({ body }) => {
          utilityBodies.push(body);
          const op = (body as { op: string }).op;
          return {
            status: 200,
            json:
              op === "search"
                ? {
                    ok: true,
                    op: "search",
                    result: { tools: [{ name: "hash-file" }] },
                  }
                : { ok: true, op },
          };
        },
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true, parked: true },
        }),
      }),
    });

    const result = await runSeatPolicyLoop(engine, {
      goal: { text: "hash a file" },
      timing,
      maxIterations: 5,
      decide: scripted([
        {
          kind: "utility",
          utility: { op: "search", query: "hash" },
        },
        {
          kind: "utility",
          utility: {
            op: "run",
            tool: "kebab-case",
            argv: ["Hello"],
          },
        },
        { kind: "done", reason: "ok" },
      ]),
      captureObservation: async () => ({ ok: true, observation: OBS }),
      settleAfterAction: async () => {
        settleCalls += 1;
      },
      sleep: async () => {},
    });

    assert.equal(result.success, true);
    assert.equal(result.stoppedReason, "done");
    assert.equal(utilityBodies.length, 2);
    assert.deepEqual(utilityBodies[0], { op: "search", query: "hash" });
    assert.deepEqual(utilityBodies[1], {
      op: "run",
      tool: "kebab-case",
      argv: ["Hello"],
    });
    assert.equal(settleCalls, 0);
    assert.equal(result.steps.filter((s) => s.decision.kind === "utility").length, 2);
    const searchStep = result.steps.find(
      (s) => s.decision.utility?.op === "search"
    );
    assert.deepEqual(searchStep?.utilityData?.result, {
      tools: [{ name: "hash-file" }],
    });
  });

  it("errors when utility payload is missing", async () => {
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true },
        }),
      }),
    });

    const result = await runSeatPolicyLoop(engine, {
      goal: { text: "x" },
      timing,
      maxIterations: 3,
      decide: scripted([{ kind: "utility" }]),
      captureObservation: async () => ({ ok: true, observation: OBS }),
      sleep: async () => {},
    });

    assert.equal(result.success, false);
    assert.equal(result.stoppedReason, "error");
    assert.match(result.error ?? "", /missing utility/);
  });

  it("respects allowedUtilityOps", async () => {
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true },
        }),
      }),
    });

    const result = await runSeatPolicyLoop(engine, {
      goal: {
        text: "x",
        allowedUtilityOps: ["search"],
      },
      timing,
      maxIterations: 3,
      decide: scripted([
        {
          kind: "utility",
          utility: { op: "run", tool: "kebab-case", argv: ["a"] },
        },
      ]),
      captureObservation: async () => ({ ok: true, observation: OBS }),
      sleep: async () => {},
    });

    assert.equal(result.success, false);
    assert.match(result.error ?? "", /allowedUtilityOps/);
  });

  it("trips stuck on repeated identical utility", async () => {
    const engine = new ComputerEngine({
      baseUrl: "http://gw",
      fetch: mockGateway({
        "POST /v1/sessions": () => ({ status: 200, json: leaseJson() }),
        "POST /v1/sessions/sess-1/utility": () => ({
          status: 200,
          json: { ok: true },
        }),
        "POST /v1/sessions/sess-1/heartbeat": () => ({
          status: 200,
          json: leaseJson(),
        }),
        "DELETE /v1/sessions/sess-1": () => ({
          status: 200,
          json: { ok: true },
        }),
      }),
    });

    const same: SeatDecision = {
      kind: "utility",
      utility: { op: "search", query: "pdf" },
    };

    const result = await runSeatPolicyLoop(engine, {
      goal: { text: "x" },
      timing,
      maxIterations: 10,
      maxSameActionStreak: 3,
      decide: scripted([same, same, same]),
      captureObservation: async () => ({ ok: true, observation: OBS }),
      sleep: async () => {},
    });

    assert.equal(result.success, false);
    assert.equal(result.stoppedReason, "stuck");
    assert.match(result.error ?? "", /same utility/);
  });

  it("utilityFingerprint is stable for equal payloads", () => {
    const a = utilityFingerprint({
      op: "run",
      tool: "kebab-case",
      argv: ["Hi"],
    });
    const b = utilityFingerprint({
      op: "run",
      tool: "kebab-case",
      argv: ["Hi"],
    });
    assert.equal(a, b);
    assert.notEqual(
      a,
      utilityFingerprint({ op: "run", tool: "kebab-case", argv: ["Bye"] })
    );
  });
});

import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  describeClientError,
  mapClientError,
  toolError,
} from "../src/errors.js";

describe("error mapper", () => {
  it("maps 409 workspace_not_ready to a wait suggestion", () => {
    const text = describeClientError({
      success: false,
      status: 409,
      code: "workspace_not_ready",
      error: 'action failed (409): {"detail":{"code":"workspace_not_ready"}}',
    });
    assert.match(text, /apron_wait_workspace/);
    assert.match(text, /still importing/);
  });

  it("maps 429 rate_limited with Retry-After", () => {
    const text = describeClientError({
      success: false,
      status: 429,
      code: "rate_limited",
      retryAfter: "12",
      error: "lease failed (429): too many requests",
    });
    assert.match(text, /Rate limited/);
    assert.match(text, /Retry after 12 seconds/);
  });

  it("maps tenant_lease_cap with the park/recycle hint", () => {
    const text = describeClientError({
      success: false,
      status: 429,
      code: "tenant_lease_cap",
      error: "lease failed (429)",
    });
    assert.match(text, /Concurrent lease cap/);
    assert.match(text, /park or recycle/i);
  });

  it("maps 403 / tenant_disabled to an access hint", () => {
    const text = describeClientError({
      success: false,
      status: 403,
      code: "tenant_disabled",
      error: "lease failed (403): tenant disabled",
    });
    assert.match(text, /access is disabled/i);
  });

  it("maps 503 to a capacity hint", () => {
    const text = describeClientError({
      success: false,
      status: 503,
      error: "lease failed (503): no free desktop seats",
    });
    assert.match(text, /capacity/i);
    assert.match(text, /retry/i);
  });

  it("maps 401 to a token hint and never echoes a token", () => {
    const text = describeClientError({
      success: false,
      status: 401,
      error: "lease failed (401): unauthorized",
    });
    assert.match(text, /COMPUTER_API_TOKEN/);
    assert.doesNotMatch(text, /Bearer\s+\S+/);
  });

  it("maps 404 session errors to a parked/expired hint", () => {
    const text = describeClientError({
      success: false,
      status: 404,
      error: "screenshot failed (404): session not found or expired",
    });
    assert.match(text, /parked or expired/i);
    assert.match(text, /apron_acquire/);
  });

  it("keeps the client's phone-only observe message intact", () => {
    const text = describeClientError({
      success: false,
      status: 404,
      error: "observe is phone-only (desktop workers return 404); lease kind=phone or use screenshot",
    });
    assert.match(text, /observe is phone-only/);
    assert.doesNotMatch(text, /apron_acquire/);
  });

  it("leaves workspace-not-found and seat-not-found alone", () => {
    const ws = describeClientError({
      success: false,
      status: 404,
      error: "workspace_export failed (404): workspace not found",
    });
    assert.match(ws, /workspace not found/);
    assert.doesNotMatch(ws, /parked or expired/i);

    const seat = describeClientError({
      success: false,
      status: 404,
      error: "lease failed (404): seat not found",
    });
    assert.match(seat, /seat not found/);
    assert.doesNotMatch(seat, /parked or expired/i);
  });

  it("maps transport errors (no status) to a reachability hint", () => {
    const text = describeClientError({
      success: false,
      error: "fetch failed",
    });
    assert.match(text, /COMPUTER_GATEWAY_URL/);
  });

  it("prefixes the tool name and returns an MCP error result", () => {
    const result = mapClientError(
      { success: false, status: 503, error: "lease failed (503): no capacity" },
      { tool: "apron_lease" }
    );
    assert.equal(result.isError, true);
    assert.equal(result.content[0]?.type, "text");
    assert.match(result.content[0]?.text ?? "", /^apron_lease failed: /);
  });

  it("toolError wraps a plain string", () => {
    const result = toolError("no active lease; call apron_lease first");
    assert.equal(result.isError, true);
    assert.equal(result.content[0]?.text, "no active lease; call apron_lease first");
  });
});

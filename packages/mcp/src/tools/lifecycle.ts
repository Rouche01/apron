/**
 * Lifecycle tools: `apron_lease`, `apron_heartbeat`, `apron_park`,
 * `apron_acquire`, `apron_recycle`, `apron_reset`, `apron_status`.
 *
 * Thin wrappers over `StickySession`; gateway failures map through
 * `mapClientError`, local preconditions return `toolError`. stdout stays
 * JSON-RPC, nothing here logs.
 */
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";
import { mapClientError, toolError } from "../errors.js";
import { createWorkspaceWaitProgress } from "../progress.js";
import {
  DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS,
  MAX_WORKSPACE_WAIT_TIMEOUT_MS,
  type StickyLeaseRecord,
  type StickySession,
} from "../session.js";

export const LIFECYCLE_TOOL_NAMES = [
  "apron_lease",
  "apron_heartbeat",
  "apron_park",
  "apron_acquire",
  "apron_recycle",
  "apron_reset",
  "apron_status",
] as const;

type LifecycleToolResult = CallToolResult;

function jsonResult(payload: Record<string, unknown>): CallToolResult {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function leasePayload(
  record: StickyLeaseRecord | null
): Record<string, unknown> {
  if (!record) return { session_id: null };
  const payload: Record<string, unknown> = {
    session_id: record.session_id,
    kind: record.kind,
    seat_id: record.seat_id,
    vnc_url: record.vnc_url,
    expires_at: record.expires_at,
    recording: record.recording,
    record_video: record.record_video,
    workspace_id: record.workspace_id,
    workspace_status: record.workspace_status,
    preserve_state: record.preserve_state,
    seat_state_status: record.seat_state_status,
    seat_work_max_bytes: record.seat_work_max_bytes,
    agent_id: record.agent_id,
    job_id: record.job_id,
  };
  if (record.workspace_status === "importing") {
    payload.hint =
      "workspace import is still in progress; call apron_wait_workspace until workspace_status is ready before acting.";
  }
  return payload;
}

function activeLeaseMessage(tool: string, session: StickySession): string {
  return `${tool}: already leased session ${
    session.getActiveSessionId() ?? "unknown"
  }; call apron_park or apron_recycle before leasing another seat.`;
}

export function registerLifecycleTools(
  server: McpServer,
  session: StickySession
): void {
  server.registerTool(
    "apron_lease",
    {
      title: "Lease an Apron seat",
      description: `Lease an exclusive Apron seat (desktop by default; kind=phone for phone; pin a physical phone with seat_id). Golden recipe: apron_workspace_create then lease with workspace_id + workspace_auto_export=true, work, then apron_recycle so artifacts survive exit. Optionally attach a workspace (workspace_id; async import — waits up to workspace_timeout_ms for workspace_status=ready, otherwise returns importing with a hint), auto-export it on park (workspace_auto_export), preserve the Firefox profile across recycle (preserve_state; desktop only, requires workspace_id — WARNING: stores browser cookies/logins in the workspace), require seat work capacity (seat_work_max_bytes), start a recording journal (record), or record seat screen video (record_video; desktop). Keeps one sticky lease in this process with auto-heartbeat until park/recycle. job_id defaults to a random per-process id (isolated per host process); pass job_id (or set APRON_JOB_ID) for cross-restart reattach.`, 
      inputSchema: {
        kind: z
          .enum(["desktop", "phone"])
          .optional()
          .describe("Seat kind; omit for desktop. kind=phone without seat_id is cloud-only."),
        seat_id: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Pin an exact seat id (required for a physical phone)."),
        job_id: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Stable job id for gateway reattach (defaults to a random per-process id; pass a stable value or set APRON_JOB_ID to resume across restarts)."),
        agent_id: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Agent id recorded on the lease (defaults to apron-mcp)."),
        ttl_sec: z
          .number()
          .int()
          .positive()
          .optional()
          .describe("Lease TTL in seconds (default 600)."),
        record: z
          .boolean()
          .optional()
          .describe("Start a recording journal for this lease."),
        record_video: z
          .boolean()
          .optional()
          .describe(
            "Record the seat screen (desktop; worker ffmpeg) for each leased interval; fetch later from /v1/recordings/{id}/video."
          ),
        workspace_id: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Desktop only: durable workspace id to attach (async import)."),
        workspace_auto_export: z
          .boolean()
          .optional()
          .describe("With workspace_id: mirror-export it on park/recycle."),
        preserve_state: z
          .boolean()
          .optional()
          .describe(
            "Desktop only, requires workspace_id: opt-in snapshot of the Firefox profile (cookies, logins, tabs) into the workspace on recycle / parked-idle sweep, restored on the next fresh lease. WARNING: stores browser credentials in the workspace; off by default."
          ),
        seat_work_max_bytes: z
          .number()
          .int()
          .positive()
          .optional()
          .describe("Desktop: require at least this many bytes of seat work capacity."),
        workspace_timeout_ms: z
          .number()
          .int()
          .positive()
          .optional()
          .describe(
            `With workspace_id: max ms to wait for the import before returning workspace_status=importing (default ${DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS}, capped at ${MAX_WORKSPACE_WAIT_TIMEOUT_MS}).`
          ),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (
      {
        kind,
        seat_id,
        job_id,
        agent_id,
        ttl_sec,
        record,
        record_video,
        workspace_id,
        workspace_auto_export,
        preserve_state,
        seat_work_max_bytes,
        workspace_timeout_ms,
      },
      extra
    ): Promise<LifecycleToolResult> => {
      if (session.hasActiveLease()) {
        return toolError(activeLeaseMessage("apron_lease", session));
      }
      const result = await session.lease({
        kind,
        seatId: seat_id,
        jobId: job_id,
        agentId: agent_id,
        ttlSec: ttl_sec,
        record,
        recordVideo: record_video,
        workspaceId: workspace_id,
        workspaceAutoExport: workspace_auto_export,
        preserveState: preserve_state,
        seatWorkMaxBytes: seat_work_max_bytes,
      });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_lease" });
      }
      if (session.getLeaseInfo()?.workspace_status === "importing") {
        // Bounded wait; a timeout or wait failure never fails the lease — the
        // payload keeps workspace_status=importing plus the apron_wait_workspace hint.
        const onProgress = createWorkspaceWaitProgress(extra);
        await session.waitWorkspace({
          timeoutMs: workspace_timeout_ms,
          ...(onProgress ? { onProgress } : {}),
        });
      }
      return jsonResult(leasePayload(session.getLeaseInfo()));
    }
  );

  server.registerTool(
    "apron_heartbeat",
    {
      title: "Extend the Apron lease",
      description:
        "Extend the active lease TTL by ttl_sec (default: current TTL). Auto-heartbeat already runs while leased; use this for manual control.",
      inputSchema: {
        ttl_sec: z
          .number()
          .int()
          .positive()
          .optional()
          .describe("New lease TTL in seconds."),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ ttl_sec }): Promise<LifecycleToolResult> => {
      if (!session.hasActiveLease()) {
        return toolError(
          "apron_heartbeat: no active lease; call apron_lease first."
        );
      }
      const result = await session.heartbeat({ ttlSec: ttl_sec });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_heartbeat" });
      }
      return jsonResult(leasePayload(session.getLeaseInfo()));
    }
  );

  server.registerTool(
    "apron_park",
    {
      title: "Park the Apron seat (soft release)",
      description:
        "Pause the seat: soft-release the active lease, keep it warm, stop auto-heartbeat, and remember the parked session id for apron_acquire. It still holds a seat slot (and stays warm) until PARKED_TTL_SEC — use apron_recycle when the task is finished or the user is done. Park does NOT export or wipe the Firefox profile (preserve_state snapshots happen on recycle / parked-idle sweep only). Announce the park and say the seat stays warm; ask before recycling if unsure.",
      inputSchema: {},
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (): Promise<LifecycleToolResult> => {
      if (!session.hasActiveLease()) {
        return toolError(
          "apron_park: no active lease to park; call apron_lease first."
        );
      }
      const result = await session.park();
      if (!result.success) {
        return mapClientError(result, { tool: "apron_park" });
      }
      const status = session.getStatus();
      return jsonResult({
        parked: true,
        session_id: status.parked_session_id,
        kind: status.kind,
        seat_id: status.seat_id,
        vnc_url: status.vnc_url,
      });
    }
  );

  server.registerTool(
    "apron_acquire",
    {
      title: "Acquire a parked Apron seat",
      description:
        "Re-lease a parked seat. Defaults to the parked session id remembered by this process (or persisted state); pass session_id to target another parked session. Re-attaches the seat's workspace when still attached.",
      inputSchema: {
        session_id: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Parked session id to acquire (defaults to the persisted parked id)."),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ session_id }): Promise<LifecycleToolResult> => {
      if (session.hasActiveLease()) {
        return toolError(activeLeaseMessage("apron_acquire", session));
      }
      if (!session_id && !session.getParkedSessionId()) {
        return toolError(
          "apron_acquire: no parked session to acquire; pass session_id or call apron_lease first."
        );
      }
      const result = await session.acquire({ sessionId: session_id });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_acquire" });
      }
      return jsonResult(leasePayload(session.getLeaseInfo()));
    }
  );

  server.registerTool(
    "apron_recycle",
    {
      title: "Recycle the Apron seat (hard wipe)",
      description:
        "Done with this seat: hard wipe and free the active or parked session (stops auto-heartbeat, clears persisted park state, frees the seat now). Durable workspaces survive; a lease with preserve_state=true exports the Firefox profile (cookies/tabs) into the attached workspace before the wipe. Use when the user signals completion, the task is complete with no follow-up expected, or to stop holding a seat slot.",
      inputSchema: {},
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (): Promise<LifecycleToolResult> => {
      const sessionId =
        session.getActiveSessionId() ?? session.getParkedSessionId();
      if (!sessionId) {
        return toolError(
          "apron_recycle: no active or parked session to recycle; call apron_lease first."
        );
      }
      const result = await session.recycle();
      if (!result.success) {
        return mapClientError(result, { tool: "apron_recycle" });
      }
      // Pass the gateway recycle body through (ok, seat_state_exported,
      // seat_state_error) while guaranteeing the local result keys.
      const data = result.data ?? {};
      const returnedId = data.session_id;
      return jsonResult({
        ...data,
        ok: typeof data.ok === "boolean" ? data.ok : true,
        recycled: true,
        session_id:
          typeof returnedId === "string" && returnedId.trim()
            ? returnedId
            : sessionId,
      });
    }
  );

  server.registerTool(
    "apron_reset",
    {
      title: "Reset the active Apron seat",
      description:
        "Reset the active seat's browser/session state without releasing the lease (POST /v1/sessions/{id}/reset). Requires an active lease. Desktop: clears the XFCE/Firefox session; the seat stays leased and the workspace stays attached.",
      inputSchema: {},
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (): Promise<LifecycleToolResult> => {
      if (!session.hasActiveLease()) {
        return toolError(
          "apron_reset: no active lease; call apron_lease first."
        );
      }
      const result = await session.reset();
      if (!result.success) {
        return mapClientError(result, { tool: "apron_reset" });
      }
      const sessionId = session.getActiveSessionId();
      return jsonResult({
        ...(result.data ?? {}),
        reset: true,
        session_id: sessionId,
      });
    }
  );

  server.registerTool(
    "apron_status",
    {
      title: "Apron session status",
      description:
        "Report the sticky session state (leased, parked, or idle): session_id, kind, seat_id, vnc_url for HITL, expires_at, recording/record_video, workspace_id/workspace_status, preserve_state, seat_state_status, seat_work_max_bytes. Local read-only; no gateway call.",
      inputSchema: {},
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
    },
    async (): Promise<LifecycleToolResult> => {
      const status = session.getStatus();
      const state = status.leased
        ? "leased"
        : status.parked_session_id
          ? "parked"
          : "idle";
      const payload: Record<string, unknown> = { state, ...status };
      if (state === "idle") {
        payload.message =
          "No active or parked session. Call apron_lease to claim a seat.";
      } else if (state === "parked") {
        payload.message =
          "Seat is parked: still warm and holding a seat slot until PARKED_TTL_SEC. Call apron_acquire to resume or apron_recycle to free it now.";
      }
      return jsonResult(payload);
    }
  );
}

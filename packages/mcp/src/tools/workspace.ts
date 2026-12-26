/**
 * Workspace tools: `apron_workspace_create`, `apron_workspace_list`,
 * `apron_workspace_get`, `apron_workspace_fork`, `apron_workspace_export`,
 * `apron_workspace_import`, `apron_wait_workspace`.
 *
 * Thin wrappers over `StickySession` (durable workspace CRUD needs no lease;
 * export/import/wait act on the active lease). Gateway failures map through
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
  type StickySession,
} from "../session.js";

export const WORKSPACE_TOOL_NAMES = [
  "apron_workspace_create",
  "apron_workspace_list",
  "apron_workspace_get",
  "apron_workspace_fork",
  "apron_workspace_export",
  "apron_workspace_import",
  "apron_wait_workspace",
] as const;

type WorkspaceToolResult = CallToolResult;

function jsonResult(payload: unknown): CallToolResult {
  return { content: [{ type: "text", text: JSON.stringify(payload) }] };
}

function noActiveLeaseError(tool: string): WorkspaceToolResult {
  return toolError(`${tool}: no active lease; call apron_lease first.`);
}

const workspaceIdSchema = z
  .string()
  .trim()
  .min(1)
  .describe("Durable workspace id (e.g. ws-…).");

export function registerWorkspaceTools(
  server: McpServer,
  session: StickySession
): void {
  server.registerTool(
    "apron_workspace_create",
    {
      title: "Create a durable workspace",
      description:
        "Create an empty durable workspace (POST /v1/workspaces), optionally labelled. Durable workspaces outlive park/recycle and are tenant-scoped.",
      inputSchema: {
        label: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Optional human-readable workspace label."),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ label }): Promise<WorkspaceToolResult> => {
      const result = await session.createWorkspace({ label });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_create" });
      }
      return jsonResult(result.data ?? {});
    }
  );

  server.registerTool(
    "apron_workspace_list",
    {
      title: "List durable workspaces",
      description:
        "List durable workspaces visible to this tenant (GET /v1/workspaces). Read-only.",
      inputSchema: {},
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (): Promise<WorkspaceToolResult> => {
      const result = await session.listWorkspaces();
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_list" });
      }
      return jsonResult(result.data ?? { workspaces: [] });
    }
  );

  server.registerTool(
    "apron_workspace_get",
    {
      title: "Get a workspace manifest",
      description:
        "Fetch one workspace manifest plus artifact list (GET /v1/workspaces/{id}). Read-only.",
      inputSchema: {
        workspace_id: workspaceIdSchema,
      },
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ workspace_id }): Promise<WorkspaceToolResult> => {
      const result = await session.getWorkspace(workspace_id);
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_get" });
      }
      return jsonResult(result.data ?? {});
    }
  );

  server.registerTool(
    "apron_workspace_fork",
    {
      title: "Fork a workspace",
      description:
        "Eager-copy a durable workspace into a new workspace id (POST /v1/workspaces/{id}/fork). Use before destructive edits; the original is untouched.",
      inputSchema: {
        workspace_id: workspaceIdSchema,
        label: z
          .string()
          .trim()
          .min(1)
          .optional()
          .describe("Optional label for the forked workspace."),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ workspace_id, label }): Promise<WorkspaceToolResult> => {
      const result = await session.forkWorkspace(workspace_id, { label });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_fork" });
      }
      return jsonResult(result.data ?? {});
    }
  );

  server.registerTool(
    "apron_workspace_export",
    {
      title: "Export the active seat work dir to a workspace",
      description:
        "Mirror the active seat's SEAT_WORK_DIR into a durable workspace (POST /v1/sessions/{id}/workspace/export). Upserts seat paths and prunes durable paths absent from the seat; fork first to branch. Requires an active lease and workspace_status=ready.",
      inputSchema: {
        workspace_id: workspaceIdSchema,
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ workspace_id }): Promise<WorkspaceToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("apron_workspace_export");
      }
      const result = await session.workspaceExport(workspace_id);
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_export" });
      }
      return jsonResult(result.data ?? {});
    }
  );

  server.registerTool(
    "apron_workspace_import",
    {
      title: "Import a workspace into the active seat work dir",
      description:
        "Copy a durable workspace into the active seat's SEAT_WORK_DIR (POST /v1/sessions/{id}/workspace/import; replace defaults to true). Requires an active lease and workspace_status=ready.",
      inputSchema: {
        workspace_id: workspaceIdSchema,
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async ({ workspace_id }): Promise<WorkspaceToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("apron_workspace_import");
      }
      const result = await session.workspaceImport(workspace_id);
      if (!result.success) {
        return mapClientError(result, { tool: "apron_workspace_import" });
      }
      return jsonResult(result.data ?? {});
    }
  );

  server.registerTool(
    "apron_wait_workspace",
    {
      title: "Wait for workspace import to finish",
      description: `Poll heartbeat until workspace_status is ready (or failed), bounded by timeout_ms (default ${DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS}ms, max ${MAX_WORKSPACE_WAIT_TIMEOUT_MS}ms). Use after apron_lease returns workspace_status=importing before acting or using workspace I/O.`,
      inputSchema: {
        timeout_ms: z
          .number()
          .int()
          .positive()
          .optional()
          .describe(
            `Max wait in ms (default ${DEFAULT_WORKSPACE_WAIT_TIMEOUT_MS}, capped at ${MAX_WORKSPACE_WAIT_TIMEOUT_MS}).`
          ),
      },
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async ({ timeout_ms }, extra): Promise<WorkspaceToolResult> => {
      if (!session.hasActiveLease()) {
        return noActiveLeaseError("apron_wait_workspace");
      }
      const onProgress = createWorkspaceWaitProgress(extra);
      const result = await session.waitWorkspace({
        timeoutMs: timeout_ms,
        ...(onProgress ? { onProgress } : {}),
      });
      if (!result.success) {
        return mapClientError(result, { tool: "apron_wait_workspace" });
      }
      return jsonResult(result.data ?? {});
    }
  );
}

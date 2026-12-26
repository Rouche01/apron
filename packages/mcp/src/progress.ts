/**
 * Best-effort MCP progress notifications for long waits.
 *
 * Emits `notifications/progress` only when the caller supplied a progress
 * token on the request (`extra._meta?.progressToken`); without one, callers
 * get `null` and do nothing. Notification failures never fail the tool call.
 */
import type { ProgressNotification } from "@modelcontextprotocol/sdk/types.js";

export interface ProgressExtra {
  _meta?: { progressToken?: string | number } | undefined;
  sendNotification: (notification: ProgressNotification) => Promise<void>;
}

export type ProgressReporter = (
  progress: number,
  message?: string
) => Promise<void>;

export interface WorkspaceWaitProgressLike {
  elapsed_ms: number;
  timeout_ms: number;
  workspace_status: string | null;
}

/**
 * Build a progress reporter bound to the request's progress token, or `null`
 * when the host did not ask for progress.
 */
export function createProgressReporter(
  extra: ProgressExtra | null | undefined
): ProgressReporter | null {
  const token = extra?._meta?.progressToken;
  if (token === undefined || token === null) return null;
  let lastProgress = 0;
  return async (progress: number, message?: string): Promise<void> => {
    const next =
      Number.isFinite(progress) && progress > lastProgress
        ? progress
        : lastProgress + 1;
    lastProgress = next;
    const params: ProgressNotification["params"] = {
      progressToken: token,
      progress: next,
    };
    if (message !== undefined) params.message = message;
    try {
      await extra!.sendNotification({
        method: "notifications/progress",
        params,
      });
    } catch {
      /* progress is advisory; never fail the tool call */
    }
  };
}

/**
 * Adapt a workspace-wait progress update to an MCP progress notification.
 * Returns `undefined` when no progress token was supplied.
 */
export function createWorkspaceWaitProgress(
  extra: ProgressExtra | null | undefined
):
  | ((update: WorkspaceWaitProgressLike) => Promise<void>)
  | undefined {
  const report = createProgressReporter(extra);
  if (!report) return undefined;
  return async (update: WorkspaceWaitProgressLike): Promise<void> => {
    await report(
      Math.max(1, Math.round(update.elapsed_ms)),
      `workspace_status=${update.workspace_status ?? "unknown"} (${update.elapsed_ms}ms of ${update.timeout_ms}ms)`
    );
  };
}

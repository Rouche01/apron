/** Fail-closed checks for seat-vision (mirrors demos/utility_loop.py evidence bar). */

export class EvidenceError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EvidenceError";
  }
}

export function fail(message: string): never {
  throw new EvidenceError(message);
}

export interface RecordingEvidence {
  sessionId: string;
  eventCount: number;
  kinds: string[];
  actionCount: number;
  screenshotCount: number;
}

export async function assertRecordingJournal(args: {
  baseUrl: string;
  token: string;
  sessionId: string;
  jobId: string;
}): Promise<RecordingEvidence> {
  const base = args.baseUrl.replace(/\/$/, "");
  const headers = {
    Authorization: `Bearer ${args.token}`,
    Accept: "application/json",
  };

  const listRes = await fetch(
    `${base}/v1/recordings?job_id=${encodeURIComponent(args.jobId)}&limit=50`,
    { headers },
  );
  if (!listRes.ok) {
    fail(`GET /v1/recordings?job_id=… → HTTP ${listRes.status}`);
  }
  const listed = (await listRes.json()) as {
    recordings?: Array<{ session_id?: string }>;
  };
  const rows = listed.recordings ?? [];
  if (!rows.some((r) => r.session_id === args.sessionId)) {
    fail(
      `session ${args.sessionId} missing from GET /v1/recordings?job_id=${args.jobId}`,
    );
  }

  const manRes = await fetch(`${base}/v1/recordings/${args.sessionId}`, {
    headers,
  });
  if (!manRes.ok) {
    fail(`GET /v1/recordings/${args.sessionId} → HTTP ${manRes.status}`);
  }
  const manifest = (await manRes.json()) as {
    events?: Array<{ kind?: string }>;
  };
  const events = manifest.events ?? [];
  const kinds = events.map((e) => e.kind).filter(Boolean) as string[];
  const screenshotCount = kinds.filter((k) => k === "screenshot").length;
  const actionCount = kinds.filter((k) => k === "action").length;

  if (screenshotCount < 1) {
    fail(`recording missing screenshot event; kinds=${JSON.stringify(kinds)}`);
  }
  // navigateToUrl + stub/live acts should leave action events
  if (actionCount < 1) {
    fail(
      `recording expected ≥1 action event (navigate/act); kinds=${JSON.stringify(kinds)}`,
    );
  }

  return {
    sessionId: args.sessionId,
    eventCount: events.length,
    kinds,
    actionCount,
    screenshotCount,
  };
}

export function assertLeaseRecording(leaseData: Record<string, unknown> | undefined): void {
  if (!leaseData || leaseData.recording !== true) {
    fail(`expected lease.recording=true, got ${JSON.stringify(leaseData?.recording)}`);
  }
}

export function assertLoopBasics(args: {
  sessionId: string | null | undefined;
  vncUrl: string | null | undefined;
  stoppedReason: string;
  stepCount: number;
}): void {
  if (!args.sessionId) fail("missing session_id after lease");
  if (!args.vncUrl) fail("missing vnc_url after lease");
  if (args.stepCount < 1) fail(`expected ≥1 loop step, got ${args.stepCount}`);
  if (args.stoppedReason === "error" || args.stoppedReason === "stuck") {
    fail(`loop stopped with ${args.stoppedReason}`);
  }
}

/** Fail-closed checks for seat-hybrid. */

export class EvidenceError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EvidenceError";
  }
}

export function fail(message: string): never {
  throw new EvidenceError(message);
}

export interface HybridJournalEvidence {
  sessionId: string;
  eventCount: number;
  kinds: string[];
  screenshotCount: number;
  actionCount: number;
  utilityOps: string[];
  runFiles: string[];
}

export async function resolveLatestRecordingSessionId(args: {
  baseUrl: string;
  token: string;
  jobId: string;
}): Promise<string> {
  const base = args.baseUrl.replace(/\/$/, "");
  const res = await fetch(
    `${base}/v1/recordings?job_id=${encodeURIComponent(args.jobId)}&limit=1`,
    {
      headers: {
        Authorization: `Bearer ${args.token}`,
        Accept: "application/json",
      },
    },
  );
  if (!res.ok) {
    fail(`GET /v1/recordings?job_id=… → HTTP ${res.status}`);
  }
  const body = (await res.json()) as {
    recordings?: Array<{ session_id?: string }>;
  };
  const sid = body.recordings?.[0]?.session_id;
  if (!sid) {
    fail(`no recording for job_id=${args.jobId}`);
  }
  return sid;
}

export async function assertHybridJournal(args: {
  baseUrl: string;
  token: string;
  sessionId: string;
  jobId: string;
  outputName: string;
}): Promise<HybridJournalEvidence> {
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
  if (!(listed.recordings ?? []).some((r) => r.session_id === args.sessionId)) {
    fail(`session ${args.sessionId} missing from recordings list`);
  }

  const manRes = await fetch(`${base}/v1/recordings/${args.sessionId}`, {
    headers,
  });
  if (!manRes.ok) {
    fail(`GET /v1/recordings/${args.sessionId} → HTTP ${manRes.status}`);
  }
  const manifest = (await manRes.json()) as {
    events?: Array<{
      kind?: string;
      body?: {
        op?: string;
        tool?: string;
        ok?: boolean;
        files?: unknown;
      };
    }>;
  };
  const events = manifest.events ?? [];
  const kinds = events.map((e) => e.kind).filter(Boolean) as string[];
  const screenshotCount = kinds.filter((k) => k === "screenshot").length;
  const actionCount = kinds.filter((k) => k === "action").length;
  const utilityEvents = events.filter((e) => e.kind === "utility");
  const utilityOps = utilityEvents
    .map((e) => e.body?.op)
    .filter((op): op is string => Boolean(op));

  if (screenshotCount < 1) {
    fail(`expected screenshot events; kinds=${JSON.stringify(kinds)}`);
  }
  if (actionCount < 1) {
    fail(
      `expected navigate/action events; kinds=${JSON.stringify(kinds)}`,
    );
  }
  for (const op of ["search", "describe", "run"] as const) {
    if (!utilityOps.includes(op)) {
      fail(
        `recording missing utility op=${op}; ops=${JSON.stringify(utilityOps)}`,
      );
    }
  }

  const runEv = utilityEvents.find((e) => e.body?.op === "run");
  if (!runEv?.body || runEv.body.ok !== true) {
    fail(`utility run not ok in journal: ${JSON.stringify(runEv?.body)}`);
  }
  const filesRaw = runEv.body.files;
  const runFiles = Array.isArray(filesRaw)
    ? filesRaw.map(String)
    : [];
  if (!runFiles.some((f) => f === args.outputName || f.endsWith(`/${args.outputName}`))) {
    fail(
      `expected utility files to include ${args.outputName}, got ${JSON.stringify(runFiles)}`,
    );
  }

  return {
    sessionId: args.sessionId,
    eventCount: events.length,
    kinds,
    screenshotCount,
    actionCount,
    utilityOps,
    runFiles,
  };
}

export function assertLoopBasics(args: {
  sessionId: string | null | undefined;
  stoppedReason: string;
  stepCount: number;
  utilitySteps: number;
}): void {
  if (!args.sessionId) fail("missing session_id (recording journal)");
  if (args.stepCount < 4) {
    fail(`expected ≥4 steps (3 utility + done), got ${args.stepCount}`);
  }
  if (args.utilitySteps < 3) {
    fail(`expected ≥3 utility steps, got ${args.utilitySteps}`);
  }
  if (args.stoppedReason === "error" || args.stoppedReason === "stuck") {
    fail(`loop stopped with ${args.stoppedReason}`);
  }
}

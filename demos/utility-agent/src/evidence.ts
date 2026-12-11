import type { UtilityExpect } from "./plan.js";

/** Fail-closed checks for utility-agent. */

export class EvidenceError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EvidenceError";
  }
}

export function fail(message: string): never {
  throw new EvidenceError(message);
}

export interface UtilityJournalEvidence {
  sessionId: string;
  eventCount: number;
  utilityOps: string[];
  runTool?: string;
  runOk?: boolean;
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

export async function assertUtilityJournal(args: {
  baseUrl: string;
  token: string;
  sessionId: string;
  jobId: string;
  tool: string;
}): Promise<UtilityJournalEvidence> {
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
  const utilityEvents = events.filter((e) => e.kind === "utility");
  const utilityOps = utilityEvents
    .map((e) => e.body?.op)
    .filter((op): op is string => Boolean(op));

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
  if (runEv.body.tool !== args.tool) {
    fail(`expected run tool=${args.tool}, got ${runEv.body.tool}`);
  }
  const filesRaw = runEv.body.files;
  const runFiles = Array.isArray(filesRaw) ? filesRaw.map(String) : [];

  return {
    sessionId: args.sessionId,
    eventCount: events.length,
    utilityOps,
    runTool: runEv.body.tool,
    runOk: runEv.body.ok,
    runFiles,
  };
}

/** Pull kebab text from a live utility run response body. */
export function kebabTextFromRun(data: Record<string, unknown> | undefined): string {
  if (!data) return "";
  const result = data.result;
  if (result && typeof result === "object" && !Array.isArray(result)) {
    const obj = result as Record<string, unknown>;
    for (const key of ["text", "output", "result", "value"]) {
      const val = obj[key];
      if (typeof val === "string" && val.trim()) return val.trim();
    }
  }
  const stdout = typeof data.stdout === "string" ? data.stdout.trim() : "";
  if (!stdout) return "";
  try {
    const obj = JSON.parse(stdout) as unknown;
    if (typeof obj === "string") return obj.trim();
    if (obj && typeof obj === "object" && !Array.isArray(obj)) {
      const rec = obj as Record<string, unknown>;
      for (const key of ["text", "output", "result", "value"]) {
        const val = rec[key];
        if (typeof val === "string" && val.trim()) return val.trim();
      }
    }
  } catch {
    const first = stdout.split("\n")[0]?.trim() ?? "";
    if (first && !first.startsWith("{")) return first;
  }
  return stdout;
}

export function assertExpectation(
  expect: UtilityExpect,
  args: {
    runData: Record<string, unknown> | undefined;
    runFiles: string[];
  },
): string {
  if (expect.kind === "files") {
    const ok = args.runFiles.some(
      (f) => f === expect.name || f.endsWith(`/${expect.name}`),
    );
    if (!ok) {
      fail(
        `expected output file ${expect.name}, got ${JSON.stringify(args.runFiles)}`,
      );
    }
    return expect.name;
  }

  const text = kebabTextFromRun(args.runData);
  const normalized = text.trim().toLowerCase().replace(/_/g, "-");
  if (!normalized.includes(expect.text)) {
    fail(
      `expected kebab ${JSON.stringify(expect.text)}, got ${JSON.stringify(text)}`,
    );
  }
  return text;
}

export function assertLoopBasics(args: {
  sessionId: string | null | undefined;
  stoppedReason: string;
  utilitySteps: number;
}): void {
  if (!args.sessionId) fail("missing session_id (recording journal)");
  if (args.utilitySteps < 3) {
    fail(`expected ≥3 utility steps, got ${args.utilitySteps}`);
  }
  if (args.stoppedReason === "error" || args.stoppedReason === "stuck") {
    fail(`loop stopped with ${args.stoppedReason}`);
  }
}

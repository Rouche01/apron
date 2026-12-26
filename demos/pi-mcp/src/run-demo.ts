/**
 * pi + MCP shift-handoff demo.
 *
 * Agent A (MCP process #1) leases desk1 with a durable workspace, does real
 * GUI work (types a note into the seat work dir through xfce4-terminal),
 * parks so the workspace is mirrored, and releases the seat.
 * Agent B (a fresh MCP process with clean sticky state) leases desk2 with the
 * same workspace, sees Agent A's file in the manifest, appends to it from the
 * GUI, forks the workspace, and recycles the seat.
 *
 * Every gateway interaction goes through MCP `tools/list` / `tools/call`; the
 * direct gateway HTTP calls are the optional seat lookup and the post-run
 * recording video downloads (GET /v1/recordings → GET /v1/recordings/{id}/video).
 */
import {
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { loadEnvFiles } from "./load-env.js";
import {
  DemoError,
  McpAgent,
  firstImage,
  parseJson,
  type ToolResult,
} from "./mcp-agent.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEMO_ROOT = resolve(HERE, "..");
const REPO_ROOT = resolve(DEMO_ROOT, "../..");
const OUT_DIR = resolve(DEMO_ROOT, ".out");
const DEFAULT_SERVER_ENTRY = resolve(REPO_ROOT, "packages/mcp/dist/index.js");

const WORKSPACE_LABEL = "demo-shift";
const FORK_LABEL = "demo-shift-fork";
const NOTE_FILE = "note.txt";
const PART_1 = "part1-from-agent-A";
const PART_2 = "part2-from-agent-B";
/** `echo <PART_1> > note.txt` leaves one line. */
const PART_1_BYTES = Buffer.byteLength(`${PART_1}\n`, "utf8");
/** `echo <PART_2> >> note.txt` appends a second line. */
const PART_2_BYTES = Buffer.byteLength(`${PART_1}\n${PART_2}\n`, "utf8");

/** xfce4-terminal spawn + shell prompt before typing. */
const TERMINAL_OPEN_MS = 3_000;
/** `echo` + shell prompt after Return before reading the seat work dir. */
const TERMINAL_SETTLE_MS = 1_500;
const GUI_ATTEMPTS = 3;

const REQUIRED_TOOLS = [
  "apron_version",
  "apron_lease",
  "apron_park",
  "apron_acquire",
  "apron_recycle",
  "apron_status",
  "apron_wait_workspace",
  "apron_workspace_create",
  "apron_workspace_get",
  "apron_workspace_export",
  "apron_workspace_fork",
  "computer_screenshot",
  "computer_click",
  "computer_type",
  "computer_key",
];

const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const MP4_FTYP = Buffer.from("ftyp");
/** A real desktop clip is far larger; a tiny file means the capture failed. */
const MIN_VIDEO_BYTES = 10 * 1024;

const createdAgents: McpAgent[] = [];
let passed = 0;

// --- logging -----------------------------------------------------------------

function step(title: string): void {
  console.log(`\n${title}`);
}

function info(message: string): void {
  console.log(`  … ${message}`);
}

function expect(label: string, condition: boolean, detail = ""): asserts condition {
  const suffix = detail ? ` — ${detail}` : "";
  if (condition) {
    passed += 1;
    console.log(`  [PASS] ${label}${suffix}`);
    return;
  }
  console.log(`  [FAIL] ${label}${suffix}`);
  throw new DemoError(`${label}${detail ? `: ${detail}` : ""}`);
}

function sleep(ms: number): Promise<void> {
  return new Promise((done) => setTimeout(done, ms));
}

// --- payload helpers ---------------------------------------------------------

interface Artifact {
  path: string;
  bytes: number;
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function artifactsOf(meta: Record<string, unknown>): Artifact[] {
  const raw = meta.artifacts;
  if (!Array.isArray(raw)) return [];
  const out: Artifact[] = [];
  for (const item of raw) {
    const entry = record(item);
    const path = typeof entry.path === "string" ? entry.path : "";
    const bytes = typeof entry.bytes === "number" ? entry.bytes : -1;
    if (path) out.push({ path, bytes });
  }
  return out;
}

function findArtifact(list: Artifact[], path: string): Artifact | null {
  return list.find((item) => item.path === path) ?? null;
}

function describeArtifacts(list: Artifact[]): string {
  if (list.length === 0) return "artifacts=[]";
  return `artifacts=[${list.map((item) => `${item.path}(${item.bytes}B)`).join(", ")}]`;
}

function stringField(payload: Record<string, unknown>, key: string): string {
  const value = payload[key];
  return typeof value === "string" ? value : "";
}

interface DownloadedVideo {
  path: string;
  bytes: number;
}

/**
 * Fetch the recorded screen video for a job (optional feature): list
 * `GET /v1/recordings?job_id=…`, then pull `GET /v1/recordings/{id}/video`.
 * Absence (video not enabled / ffmpeg missing) is non-fatal and returns null.
 */
async function downloadRecordingVideo(
  gatewayUrl: string,
  token: string,
  jobId: string,
  fileName: string
): Promise<DownloadedVideo | null> {
  const base = gatewayUrl.replace(/\/$/, "");
  const headers = { Authorization: `Bearer ${token}` };
  let listed: Response;
  try {
    listed = await fetch(
      `${base}/v1/recordings?job_id=${encodeURIComponent(jobId)}`,
      { headers }
    );
  } catch (error) {
    info(
      `video lookup failed for job ${jobId} (${
        error instanceof Error ? error.message : String(error)
      }) — skipping video download`
    );
    return null;
  }
  if (!listed.ok) {
    info(`video lookup GET /v1/recordings → HTTP ${listed.status} — skipping`);
    return null;
  }
  const body = record(await listed.json());
  const rows = (Array.isArray(body.recordings) ? body.recordings : []).map(
    (row) => record(row)
  );
  for (const row of rows) {
    const id = stringField(row, "session_id");
    if (!id) continue;
    let response: Response;
    try {
      response = await fetch(
        `${base}/v1/recordings/${encodeURIComponent(id)}/video`,
        { headers }
      );
    } catch {
      continue;
    }
    if (!response.ok) continue;
    const bytes = Buffer.from(await response.arrayBuffer());
    if (bytes.length === 0) continue;
    const filePath = resolve(OUT_DIR, fileName);
    writeFileSync(filePath, bytes);
    return { path: filePath, bytes: bytes.length };
  }
  return null;
}

// --- seat discovery ----------------------------------------------------------

interface SeatRow {
  id?: string;
  kind?: string;
  state?: string;
  worker_base_url?: string;
}

/** Optional seat lookup (the demo's only direct gateway HTTP): two desktop seats. */
async function resolveSeats(
  gatewayUrl: string,
  token: string
): Promise<{ seatA: string; seatB: string; source: string }> {
  const envA = process.env.APRON_DEMO_SEAT_A?.trim() ?? "";
  const envB = process.env.APRON_DEMO_SEAT_B?.trim() ?? "";
  if (envA && envB) {
    return { seatA: envA, seatB: envB, source: "APRON_DEMO_SEAT_A/B" };
  }
  let response: Response;
  try {
    response = await fetch(`${gatewayUrl.replace(/\/$/, "")}/v1/seats`, {
      headers: { Authorization: `Bearer ${token}` },
    });
  } catch (error) {
    throw new DemoError(
      `seat lookup GET /v1/seats failed (${error instanceof Error ? error.message : String(error)}) — is the Compose stack up? (docker compose up -d)`
    );
  }
  if (!response.ok) {
    throw new DemoError(
      `seat lookup GET /v1/seats → HTTP ${response.status} — check COMPUTER_API_TOKEN`
    );
  }
  const body = record(await response.json());
  const seats = (Array.isArray(body.seats) ? body.seats : [])
    .map((row) => record(row) as SeatRow)
    .filter((row) => row.kind === "desktop" && typeof row.id === "string");
  if (seats.length < 2) {
    throw new DemoError(
      `need two kind=desktop seats in the inventory, found ${seats.length} (${seats.map((row) => row.id).join(", ") || "none"})`
    );
  }
  const first = seats[0];
  const second = seats[1];
  return {
    seatA: envA || first.id || "",
    seatB: envB || second.id || "",
    source: `GET /v1/seats → ${first.id} (${first.worker_base_url ?? "?"}), ${second.id} (${second.worker_base_url ?? "?"})`,
  };
}

// --- GUI step ----------------------------------------------------------------

/**
 * Deterministic desktop route: XFCE binds `<Primary><Alt>t` to
 * `exo-open --launch TerminalEmulator`, so ctrl+alt+t opens xfce4-terminal on
 * the focused workspace and xdotool typing lands in its shell.
 */
async function typeTerminalCommand(
  agent: McpAgent,
  command: string
): Promise<void> {
  await agent.call("computer_key", { key: "ctrl+alt+t" });
  await sleep(TERMINAL_OPEN_MS);
  await agent.call("computer_type", { text: command });
  await agent.call("computer_key", { key: "Return" });
  await sleep(TERMINAL_SETTLE_MS);
}

/** `computer_screenshot` → assert an image block, save the PNG, return its session id. */
async function captureScreenshot(
  agent: McpAgent,
  fileName: string
): Promise<string> {
  const result: ToolResult = await agent.call("computer_screenshot", {});
  const image = firstImage(result);
  expect(
    "computer_screenshot returns an image content block",
    image !== null,
    `content types=[${result.content.map((block) => block.type).join(", ")}]`
  );
  expect(
    "image block is image/png",
    image.mimeType === "image/png",
    `mimeType=${image.mimeType}`
  );
  const png = Buffer.from(image.data, "base64");
  expect(
    "screenshot payload is a PNG",
    png.subarray(0, PNG_MAGIC.length).equals(PNG_MAGIC),
    `${png.length} bytes`
  );
  writeFileSync(resolve(OUT_DIR, fileName), png);
  const shotInfo = parseJson<Record<string, unknown>>(result, "computer_screenshot");
  info(`saved ${resolve(OUT_DIR, fileName)} (${png.length} bytes)`);
  return stringField(shotInfo, "session_id");
}

// --- Agent A -----------------------------------------------------------------

interface AgentContext {
  seatId: string;
  jobId: string;
  notePath: string;
}

async function runAgentA(agent: McpAgent, ctx: AgentContext): Promise<string> {
  step(`=== Agent A — MCP process #1 (${agent.name}), seat ${ctx.seatId} ===`);
  const tools = await agent.connect();
  const missing = REQUIRED_TOOLS.filter((name) => !tools.includes(name));
  expect(
    "tools/list exposes the @useapron/mcp lifecycle, desktop, and workspace tools",
    missing.length === 0,
    missing.length
      ? `missing: ${missing.join(", ")}`
      : `${tools.length} tools listed`
  );

  step(`[A1] apron_workspace_create { label: "${WORKSPACE_LABEL}" }`);
  const created = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_create", { label: WORKSPACE_LABEL }),
    "apron_workspace_create"
  );
  const workspaceId = stringField(created, "id");
  expect(
    "apron_workspace_create returns a durable workspace id",
    workspaceId.length > 0,
    `id=${workspaceId || "(none)"} label=${stringField(created, "label")}`
  );

  step(
    `[A2] apron_lease { kind: "desktop", seat_id: "${ctx.seatId}", workspace_id, workspace_auto_export: true, record: true, record_video: true }`
  );
  const lease = parseJson<Record<string, unknown>>(
    await agent.call("apron_lease", {
      kind: "desktop",
      seat_id: ctx.seatId,
      agent_id: "demo-agent-a",
      job_id: ctx.jobId,
      workspace_id: workspaceId,
      workspace_auto_export: true,
      record: true,
      record_video: true,
    }),
    "apron_lease"
  );
  const leaseSession = stringField(lease, "session_id");
  expect(
    "apron_lease claimed the pinned seat",
    leaseSession.length > 0 && lease.seat_id === ctx.seatId,
    `session=${leaseSession} seat=${String(lease.seat_id)}`
  );
  expect(
    "apron_lease attached the durable workspace",
    lease.workspace_id === workspaceId,
    `workspace_id=${String(lease.workspace_id)} (expected ${workspaceId}; a parked seat left by an earlier run keeps its old attach — recycle it or wait PARKED_TTL_SEC)`
  );
  expect(
    "apron_lease started a recording journal",
    Boolean(lease.recording),
    `recording=${JSON.stringify(lease.recording)}`
  );
  info(
    `seat video record_video=${JSON.stringify(lease.record_video)}${
      lease.record_video ? "" : " (optional — worker ffmpeg missing or older image?)"
    }`
  );
  const vncA = stringField(lease, "vnc_url");
  if (vncA) {
    info(`live watch (noVNC): ${vncA}`);
  }
  let workspaceStatus = stringField(lease, "workspace_status");
  if (workspaceStatus === "importing") {
    info("workspace_status=importing — calling apron_wait_workspace");
    const waited = parseJson<Record<string, unknown>>(
      await agent.call("apron_wait_workspace", { timeout_ms: 60_000 }),
      "apron_wait_workspace"
    );
    workspaceStatus = stringField(waited, "workspace_status");
  }
  expect(
    "workspace import finished (workspace_status=ready)",
    workspaceStatus === "ready",
    `workspace_status=${workspaceStatus || "(none)"}`
  );

  step("[A3] computer_screenshot → .out/agentA.png");
  const shotSession = await captureScreenshot(agent, "agentA.png");
  expect(
    "screenshot came from the leased session",
    shotSession === leaseSession,
    `session=${shotSession}`
  );

  step(`[A4] GUI step — xfce4-terminal via ctrl+alt+t, then echo ${PART_1} > ${ctx.notePath}`);
  const firstCommand = `echo ${PART_1} > ${ctx.notePath}`;
  let lastPark: Record<string, unknown> | null = null;
  let manifestArtifacts: Artifact[] = [];
  let actual = "";
  for (let attempt = 1; attempt <= GUI_ATTEMPTS; attempt += 1) {
    await typeTerminalCommand(agent, firstCommand);
    await captureScreenshot(agent, "agentA-terminal.png");
    lastPark = parseJson<Record<string, unknown>>(
      await agent.call("apron_park", {}),
      "apron_park"
    );
    const manifest = parseJson<Record<string, unknown>>(
      await agent.call("apron_workspace_get", { workspace_id: workspaceId }),
      "apron_workspace_get"
    );
    manifestArtifacts = artifactsOf(manifest);
    const note = findArtifact(manifestArtifacts, NOTE_FILE);
    if (note && note.bytes === PART_1_BYTES) {
      actual = `note.txt=${note.bytes}B`;
      break;
    }
    actual = `${describeArtifacts(manifestArtifacts)}`;
    if (attempt < GUI_ATTEMPTS) {
      info(
        `attempt ${attempt}: ${NOTE_FILE} not in the workspace yet (${actual}) — acquiring the parked seat and retrying the terminal step`
      );
      await agent.call("apron_acquire", {});
    }
  }

  step("[A5] apron_park → workspace auto-export mirrored the GUI-written file");
  expect(
    "apron_park soft-released the seat (warm park)",
    lastPark?.parked === true && stringField(lastPark ?? {}, "session_id") === leaseSession,
    `session=${stringField(lastPark ?? {}, "session_id")}`
  );
  const noteAfterPark = findArtifact(manifestArtifacts, NOTE_FILE);
  expect(
    "workspace auto-export mirrored note.txt on park",
    noteAfterPark !== null && noteAfterPark.bytes === PART_1_BYTES,
    `${describeArtifacts(manifestArtifacts)} (expected ${NOTE_FILE}=${PART_1_BYTES}B)`
  );
  const parkedStatus = parseJson<Record<string, unknown>>(
    await agent.call("apron_status", {}),
    "apron_status"
  );
  expect(
    "apron_status reports the parked session",
    parkedStatus.leased === false && parkedStatus.state === "parked",
    `state=${String(parkedStatus.state)} parked_session_id=${String(parkedStatus.parked_session_id)}`
  );

  step("[A6] apron_recycle on the parked seat — Agent B resumes on a different seat");
  const recycled = parseJson<Record<string, unknown>>(
    await agent.call("apron_recycle", {}),
    "apron_recycle"
  );
  expect(
    "apron_recycle freed the seat Agent A parked",
    recycled.recycled === true,
    `session=${stringField(recycled, "session_id")}`
  );
  const durable = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_get", { workspace_id: workspaceId }),
    "apron_workspace_get"
  );
  const noteAfterRecycle = findArtifact(artifactsOf(durable), NOTE_FILE);
  expect(
    "durable workspace keeps note.txt after Agent A's recycle",
    noteAfterRecycle !== null && noteAfterRecycle.bytes === PART_1_BYTES,
    `${describeArtifacts(artifactsOf(durable))}`
  );
  info("Agent A shift over — closing its MCP process");
  return workspaceId;
}

// --- Agent B -----------------------------------------------------------------

async function runAgentB(
  agent: McpAgent,
  ctx: AgentContext & { workspaceId: string }
): Promise<{ forkId: string; artifacts: Artifact[] }> {
  step(`=== Agent B — fresh MCP process (${agent.name}), seat ${ctx.seatId} ===`);
  const tools = await agent.connect();
  expect(
    "tools/list works on the fresh MCP process",
    tools.includes("apron_lease") && tools.includes("apron_workspace_get"),
    `${tools.length} tools listed`
  );
  const before = parseJson<Record<string, unknown>>(
    await agent.call("apron_status", {}),
    "apron_status"
  );
  expect(
    "Agent B starts clean (no lease, no parked session)",
    before.leased === false && before.state === "idle",
    `state=${String(before.state)} leased=${String(before.leased)}`
  );

  step(
    `[B1] apron_lease { kind: "desktop", seat_id: "${ctx.seatId}", workspace_id, record_video: true, workspace_timeout_ms: 60000 }`
  );
  const lease = parseJson<Record<string, unknown>>(
    await agent.call("apron_lease", {
      kind: "desktop",
      seat_id: ctx.seatId,
      agent_id: "demo-agent-b",
      job_id: ctx.jobId,
      workspace_id: ctx.workspaceId,
      record_video: true,
      workspace_timeout_ms: 60_000,
    }),
    "apron_lease"
  );
  const leaseSession = stringField(lease, "session_id");
  expect(
    "apron_lease claimed the second seat",
    leaseSession.length > 0 && lease.seat_id === ctx.seatId,
    `session=${leaseSession} seat=${String(lease.seat_id)}`
  );
  expect(
    "apron_lease attached the same durable workspace",
    lease.workspace_id === ctx.workspaceId,
    `workspace_id=${String(lease.workspace_id)} (expected ${ctx.workspaceId})`
  );
  const vncB = stringField(lease, "vnc_url");
  if (vncB) {
    info(`live watch (noVNC): ${vncB}`);
  }
  info(
    `seat video record_video=${JSON.stringify(lease.record_video)}${
      lease.record_video ? "" : " (optional — worker ffmpeg missing or older image?)"
    }`
  );
  let workspaceStatus = stringField(lease, "workspace_status");
  if (workspaceStatus === "importing") {
    info("workspace_status=importing — calling apron_wait_workspace");
    const waited = parseJson<Record<string, unknown>>(
      await agent.call("apron_wait_workspace", { timeout_ms: 60_000 }),
      "apron_wait_workspace"
    );
    workspaceStatus = stringField(waited, "workspace_status");
  }
  expect(
    "workspace import finished (workspace_status=ready)",
    workspaceStatus === "ready",
    `workspace_status=${workspaceStatus || "(none)"}`
  );

  step("[B2] apron_workspace_get → the handoff manifest carries Agent A's note.txt");
  const manifest = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_get", { workspace_id: ctx.workspaceId }),
    "apron_workspace_get"
  );
  const handoffArtifacts = artifactsOf(manifest);
  const handoffNote = findArtifact(handoffArtifacts, NOTE_FILE);
  expect(
    `workspace manifest lists ${NOTE_FILE} written by Agent A`,
    handoffNote !== null,
    describeArtifacts(handoffArtifacts)
  );
  expect(
    `${NOTE_FILE} carries Agent A's ${PART_1_BYTES}-byte line`,
    handoffNote.bytes === PART_1_BYTES,
    `bytes=${handoffNote.bytes}`
  );

  step("[B3] computer_screenshot → .out/agentB-before.png");
  const shotSession = await captureScreenshot(agent, "agentB-before.png");
  expect(
    "screenshot came from the second seat's session",
    shotSession === leaseSession && shotSession !== "",
    `session=${shotSession} seat=${ctx.seatId}`
  );

  step(`[B4] GUI step — append ${PART_2} to ${ctx.notePath} from a terminal`);
  const appendCommand = `echo ${PART_2} >> ${ctx.notePath}`;
  let appended = false;
  let observed = "";
  for (let attempt = 1; attempt <= GUI_ATTEMPTS; attempt += 1) {
    await typeTerminalCommand(agent, appendCommand);
    const exported = parseJson<Record<string, unknown>>(
      await agent.call("apron_workspace_export", {
        workspace_id: ctx.workspaceId,
      }),
      "apron_workspace_export"
    );
    const exportedArtifacts = artifactsOf(record(exported.workspace));
    const note = findArtifact(exportedArtifacts, NOTE_FILE);
    const bytes = note?.bytes ?? -1;
    observed = describeArtifacts(exportedArtifacts);
    if (bytes === PART_2_BYTES) {
      appended = true;
      break;
    }
    if (bytes === PART_1_BYTES && attempt < GUI_ATTEMPTS) {
      info(
        `attempt ${attempt}: ${NOTE_FILE} is still ${bytes}B — retrying the terminal step`
      );
      continue;
    }
    expect(
      `note.txt grew from ${PART_1_BYTES}B to ${PART_2_BYTES}B after the GUI append`,
      false,
      `bytes=${bytes} ${observed}`
    );
  }
  const exportedFinal = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_export", {
      workspace_id: ctx.workspaceId,
    }),
    "apron_workspace_export"
  );
  const finalArtifacts = artifactsOf(record(exportedFinal.workspace));
  const finalNote = findArtifact(finalArtifacts, NOTE_FILE);
  expect(
    `apron_workspace_export shows ${NOTE_FILE} at ${PART_2_BYTES}B (both parts)`,
    appended && finalNote !== null && finalNote.bytes === PART_2_BYTES,
    `${describeArtifacts(finalArtifacts)} (expected ${NOTE_FILE}=${PART_2_BYTES}B)`
  );

  // Evidence: show the note contents in the seat's terminal before parking/recycling.
  step(`[B4.5] computer_screenshot → .out/agentB-terminal.png (cat ${NOTE_FILE})`);
  await agent.call("computer_type", { text: `cat ${ctx.notePath}` });
  await agent.call("computer_key", { key: "Return" });
  await sleep(TERMINAL_SETTLE_MS);
  await captureScreenshot(agent, "agentB-terminal.png");

  step(`[B5] apron_workspace_fork { label: "${FORK_LABEL}" }`);
  const fork = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_fork", {
      workspace_id: ctx.workspaceId,
      label: FORK_LABEL,
    }),
    "apron_workspace_fork"
  );
  const forkId = stringField(fork, "id");
  expect(
    "apron_workspace_fork created a new durable workspace",
    forkId.length > 0 && forkId !== ctx.workspaceId,
    `fork=${forkId || "(none)"} source=${ctx.workspaceId}`
  );
  expect(
    "the fork records forked_from = the source workspace",
    fork.forked_from === ctx.workspaceId,
    `forked_from=${String(fork.forked_from)} label=${stringField(fork, "label")}`
  );
  const forkNote = findArtifact(artifactsOf(fork), NOTE_FILE);
  expect(
    "the fork copied note.txt with both parts",
    forkNote !== null && forkNote.bytes === PART_2_BYTES,
    describeArtifacts(artifactsOf(fork))
  );

  step("[B6] apron_recycle → both workspaces survive the hard wipe");
  const recycled = parseJson<Record<string, unknown>>(
    await agent.call("apron_recycle", {}),
    "apron_recycle"
  );
  expect(
    "apron_recycle hard-wiped and freed the seat",
    recycled.recycled === true,
    `session=${stringField(recycled, "session_id")}`
  );
  const after = parseJson<Record<string, unknown>>(
    await agent.call("apron_status", {}),
    "apron_status"
  );
  expect(
    "Agent B holds no lease after recycle",
    after.leased === false,
    `state=${String(after.state)}`
  );
  const sourceDurable = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_get", { workspace_id: ctx.workspaceId }),
    "apron_workspace_get"
  );
  const sourceNote = findArtifact(artifactsOf(sourceDurable), NOTE_FILE);
  expect(
    "source workspace survives recycle with the appended note.txt",
    sourceNote !== null && sourceNote.bytes === PART_2_BYTES,
    describeArtifacts(artifactsOf(sourceDurable))
  );
  const forkDurable = parseJson<Record<string, unknown>>(
    await agent.call("apron_workspace_get", { workspace_id: forkId }),
    "apron_workspace_get"
  );
  const forkDurableNote = findArtifact(artifactsOf(forkDurable), NOTE_FILE);
  expect(
    "forked workspace survives recycle with the appended note.txt",
    forkDurableNote !== null && forkDurableNote.bytes === PART_2_BYTES,
    describeArtifacts(artifactsOf(forkDurable))
  );
  info("Agent B shift over");
  return { forkId, artifacts: finalArtifacts };
}

// --- cleanup -----------------------------------------------------------------

/** Best-effort: recycle any lease a failed run left behind, then close both processes. */
async function cleanup(agent: McpAgent): Promise<void> {
  if (agent.isConnected()) {
    try {
      const status = parseJson<Record<string, unknown>>(
        await agent.call("apron_status", {}),
        "apron_status"
      );
      if (status.leased === true || status.parked_session_id) {
        info(`cleanup: recycling ${agent.name} session ${String(status.session_id ?? status.parked_session_id)}`);
        await agent.call("apron_recycle", {});
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      console.error(`  cleanup: ${agent.name}: ${message}`);
    }
  }
  await agent.close();
}

// --- entry point -------------------------------------------------------------

async function main(): Promise<void> {
  loadEnvFiles([resolve(DEMO_ROOT, ".env"), resolve(REPO_ROOT, ".env")]);

  const gatewayUrl =
    process.env.COMPUTER_GATEWAY_URL?.trim() || "http://localhost:9000";
  const token = process.env.COMPUTER_API_TOKEN?.trim() ?? "";
  if (!token) {
    throw new DemoError(
      "COMPUTER_API_TOKEN is unset — copy demos/pi-mcp/.env.example to demos/pi-mcp/.env or set it in the repo-root .env"
    );
  }
  const serverEntry =
    process.env.APRON_MCP_SERVER_ENTRY?.trim() || DEFAULT_SERVER_ENTRY;
  if (!existsSync(serverEntry)) {
    throw new DemoError(
      `MCP server entry not found: ${serverEntry}\n  build it first: cd packages/mcp && npm install && npm run build`
    );
  }
  const workDir = process.env.SEAT_WORK_DIR?.trim() || "/home/agent/work";
  const notePath = `${workDir}/${NOTE_FILE}`;

  console.log(
    "demo pi-mcp — resume after park / shift handoff (two MCP processes, one durable workspace)"
  );
  console.log(`  gateway:    ${gatewayUrl}`);
  console.log(`  MCP server: node ${serverEntry}`);

  mkdirSync(OUT_DIR, { recursive: true });
  const stateDirA = resolve(OUT_DIR, "state", "agent-a");
  const stateDirB = resolve(OUT_DIR, "state", "agent-b");
  // Fresh sticky state per run so Agent B provably starts clean.
  rmSync(stateDirA, { recursive: true, force: true });
  rmSync(stateDirB, { recursive: true, force: true });

  const seats = await resolveSeats(gatewayUrl, token);
  console.log(`  seats:      agent-a → ${seats.seatA}, agent-b → ${seats.seatB}`);
  console.log(`  seats from: ${seats.source}`);

  const runId = Date.now().toString(36);
  const agentA = new McpAgent({
    name: "agent-a",
    serverEntry,
    gatewayUrl,
    token,
    stateDir: stateDirA,
  });
  const agentB = new McpAgent({
    name: "agent-b",
    serverEntry,
    gatewayUrl,
    token,
    stateDir: stateDirB,
  });
  createdAgents.push(agentA, agentB);

  let workspaceId = "";
  let forkId = "";
  let finalArtifacts: Artifact[] = [];
  const jobIdA = `demo-shift-a-${runId}`;
  const jobIdB = `demo-shift-b-${runId}`;
  try {
    workspaceId = await runAgentA(agentA, {
      seatId: seats.seatA,
      jobId: jobIdA,
      notePath,
    });
    const result = await runAgentB(agentB, {
      seatId: seats.seatB,
      workspaceId,
      jobId: jobIdB,
      notePath,
    });
    forkId = result.forkId;
    finalArtifacts = result.artifacts;
  } finally {
    await cleanup(agentA);
    await cleanup(agentB);
  }

  step("=== Session video evidence (record_video) ===");
  const videos: Array<{ label: string; path: string; bytes: number }> = [];
  for (const [label, jobId, fileName] of [
    ["Agent A", jobIdA, "agentA.mp4"],
    ["Agent B", jobIdB, "agentB.mp4"],
  ] as const) {
    const got = await downloadRecordingVideo(gatewayUrl, token, jobId, fileName);
    if (!got) {
      info(
        `${label}: no video recorded for job ${jobId} (record_video is optional — rebuild workers with ffmpeg to capture)`
      );
      continue;
    }
    const head = readFileSync(got.path).subarray(0, 12);
    expect(
      `${label} video is a playable, non-trivial MP4 (> 10 KB)`,
      got.bytes > MIN_VIDEO_BYTES && head.includes(MP4_FTYP),
      `${got.path} (${got.bytes} bytes)`
    );
    info(`saved ${got.path} (${got.bytes} bytes)`);
    videos.push({ label, ...got });
  }

  step("=== Shift handoff complete ===");
  console.log(`  checks passed:    ${passed}`);
  console.log(`  workspace:        ${workspaceId} (${WORKSPACE_LABEL})`);
  console.log(`  forked workspace: ${forkId} (${FORK_LABEL})`);
  console.log(`  artifacts:        ${finalArtifacts.map((a) => `${a.path} (${a.bytes} B)`).join(", ")}`);
  console.log(
    `  screenshots:      ${[
      "agentA.png",
      "agentA-terminal.png",
      "agentB-before.png",
      "agentB-terminal.png",
    ]
      .map((name) => resolve(OUT_DIR, name))
      .join(", ")}`
  );
  console.log(
    `  videos:           ${
      videos.length
        ? videos.map((v) => `${v.label}: ${v.path} (${v.bytes} B)`).join(", ")
        : "(none recorded — record_video is optional)"
    }`
  );
  console.log(`  seats released:   ${seats.seatA}, ${seats.seatB}`);
  console.log(`\nRESULT: PASS — ${passed} checks`);
}

try {
  await main();
} catch (error) {
  const message = error instanceof Error ? error.message : String(error);
  console.error(`\nRESULT: FAIL — ${message}`);
  for (const agent of createdAgents) {
    const tail = agent.stderrTailText();
    if (!tail) continue;
    console.error(`\n--- ${agent.name} MCP stderr (last lines) ---\n${tail}`);
  }
  process.exitCode = 1;
}

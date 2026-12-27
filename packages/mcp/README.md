# `@useapron/mcp`

MCP stdio server for Apron: lets MCP hosts (pi, Cursor, Claude Desktop) lease and drive seats through `@useapron/client`.

| | |
|--|--|
| **Status** | v0.4.x — stdio MCP server with `apron_version`, lifecycle tools (park/recycle/watch URL), desktop + phone computer tools, and workspace tools |
| **Depends on** | [`@useapron/client`](../client) `^0.1.8` + `@modelcontextprotocol/sdk` `^1` |
| **Transport** | stdio — JSON-RPC on stdout, logs on stderr only |
| **Inference** | Out of scope — the host owns the model; this process never calls an LLM |
| **Contract** | [`docs/v1.md`](../../docs/v1.md) (gateway `/v1` stays the source of truth) · host setup: [`BINDING.md`](../../BINDING.md) §8 |
| **License** | Apache-2.0 |

## Install

Node 22+ recommended (package `engines`: Node 18+).

Run the published server with `npx`:

```bash
COMPUTER_GATEWAY_URL=http://localhost:9000 \
COMPUTER_API_TOKEN=dev-token \
  npx -y @useapron/mcp
```

From a checkout (development), build and point hosts at the built binary:

```bash
cd packages/mcp && npm install && npm run build
node /path/to/apron/packages/mcp/dist/index.js
```

pi:

```bash
pi mcp add apron -- npx -y @useapron/mcp
```

Cursor / Claude Desktop (`mcpServers`):

```json
{
  "mcpServers": {
    "apron": {
      "command": "npx",
      "args": ["-y", "@useapron/mcp"],
      "env": {
        "COMPUTER_GATEWAY_URL": "http://localhost:9000",
        "COMPUTER_API_TOKEN": "dev-token"
      }
    }
  }
}
```

## Environment

| Variable | Notes |
|----------|-------|
| `COMPUTER_GATEWAY_URL` | Gateway base URL (e.g. `http://localhost:9000`) |
| `COMPUTER_API_TOKEN` | Bearer token — env only, never a CLI flag; never logged |
| `APRON_AUTO_HEARTBEAT` | Auto-heartbeat while leased (default on); set `0` to disable |
| `APRON_ON_EXIT` | `park` (default) \| `recycle` \| `none` — what runs when the host exits (signals, stdin EOF, transport close), bounded ≤ 2s. Hosted templates should set `recycle`. `none` is a true no-op for desktop; **phone seats always recycle** |
| `APRON_JOB_ID` | Optional stable `job_id`. Default is a random per-process id (two host processes never share a seat). Set this or pass `job_id` on `apron_lease` to resume a parked seat across restarts |
| `APRON_STATE_DIR` | Directory for persisted parked-session state (only used with an explicit stable `job_id`; default `~/.apron/mcp`) |

`kind` and `agent_id` are per-lease parameters on `apron_lease`, not env vars (defaults `desktop` and `apron-mcp`).

**Golden recipe:** `apron_workspace_create` → `apron_lease { workspace_id, workspace_auto_export: true }` → work → `apron_recycle`. Attaching a workspace up front makes recycle-on-exit survive your files; autonomous exit (`APRON_ON_EXIT=recycle`, phone always) frees the seat when the host ends.

**Releasing:** `apron_park` = pause (seat stays warm and holds a seat slot until `PARKED_TTL_SEC`; `apron_acquire` resumes); `apron_recycle` = done (wipes state and frees the seat now) and reports the snapshot export in its result (`seat_state_exported`, plus `seat_state_error` on failure) when a `preserve_state` export was attempted. Parked `vnc_url` values omit per-lease `token` / `expires_at` query params; leased URLs are passed through unchanged. Announce every release and prefer recycle when the user is finished.

**Preserving browser state (`preserve_state`):** opt-in, desktop only, requires `workspace_id`. On recycle (and when a parked seat expires past `PARKED_TTL_SEC`) the gateway snapshots the Firefox profile (cookies, logins, open tabs) into the workspace's reserved `seat-state/` blob and restores it on the next fresh lease of that workspace. Not exported on park. **Credentials warning:** browser cookies/logins are persisted (not encrypted at rest) for the workspace TTL — only enable when the user wants the session to survive. Fresh desktop claims start Firefox lazily after the gateway decides whether to restore (`seat_state_status` reports `none|restoring|ready|error`).

**Watch URL (`vnc_url`):** a desktop lease's `vnc_url` carries a short-lived per-lease view token (`token` + `expires_at` query params). `apron_lease` / `apron_acquire` / `apron_status` surface it as-is so the host can open it in a browser — **treat it as a secret and never log it**. Desktop Watch is view-only by default (the token cannot enable input); from `@useapron/mcp` 0.4.1, parked `vnc_url` values omit `token` / `expires_at` (the capability is dead once parked), while leased URLs pass through unchanged. There is no MCP tool for `POST /v1/sessions/{id}/watch-control` yet — arm a one-time control code through the gateway API and have the human enter it in the Watch overlay. Phone Watch (`scrcpy-web` / cloud `watch_url`) is unchanged.

## Tools

Lifecycle, desktop + phone computer, and workspace tools are implemented. Host snippets and the resume-after-park recipe: [`BINDING.md`](../../BINDING.md) §8.

| Tool | Status |
|------|--------|
| `apron_version` | Available — reports server name/version and configured gateway URL (no network call) |
| `apron_lease` | Available — lease a desktop/phone seat (optional `seat_id`, `record`, `record_video`, `workspace_id`, `workspace_auto_export`, `preserve_state`, `seat_work_max_bytes`); with `workspace_id`, waits bounded (`workspace_timeout_ms`, default 30s) for the async import and returns `importing` + a hint on timeout. `preserve_state` snapshots the Firefox profile into the workspace on recycle (desktop only, requires `workspace_id`) |
| `apron_heartbeat` | Available — extend the active lease TTL (auto-heartbeat is on by default) |
| `apron_park` | Available — pause: soft-release the seat, keep it warm and remember the parked session id (holds a seat slot until `PARKED_TTL_SEC`); does not export or wipe the profile |
| `apron_acquire` | Available — re-lease a parked seat (defaults to the parked id remembered by this process, or persisted state with an explicit stable `job_id`) |
| `apron_recycle` | Available — done: hard wipe + free the seat now; durable workspaces survive; with `preserve_state`, exports the Firefox profile to the attached workspace first and returns the gateway result (`ok`, `recycled: true`, `session_id`, plus `seat_state_exported` / `seat_state_error` when an export was attempted) |
| `apron_reset` | Available — reset the active lease's browser/session state without releasing it (`POST /v1/sessions/{id}/reset`); requires an active lease |
| `apron_status` | Available — sticky session metadata (leased/parked/idle, `vnc_url`, workspace, `preserve_state`, `seat_state_status`, `recording` / `record_video`) |
| `computer_screenshot` | Available — PNG image content block + short session-info text block (request sparingly: screenshots are token-heavy) |
| `computer_click`, `computer_double_click`, `computer_right_click`, `computer_move` | Available — pointer actions at screenshot pixel coordinates `(x, y)` |
| `computer_type`, `computer_key`, `computer_scroll` | Available — type text, press a key/chord, scroll wheel repeats (`direction` up/down, `amount` 1..50) |
| `computer_utility` | Available — desktop Kimoyo `search` / `describe` / `run` (worker `UTILITY_TOOLS=1`; phone seats return a desktop-only error) |
| `apron_wait_workspace` | Available — poll the active lease until `workspace_status` is `ready` (or `failed`); optional `timeout_ms` (default 30s, max 120s) |
| `apron_workspace_create` | Available — create a durable workspace (optional `label`) |
| `apron_workspace_list` | Available — list tenant-scoped durable workspaces (read-only) |
| `apron_workspace_get` | Available — workspace manifest + artifact list (`workspace_id`; read-only) |
| `apron_workspace_fork` | Available — eager-copy a workspace into a new id (`workspace_id`, optional `label`) |
| `apron_workspace_export` | Available — mirror the active seat work dir → durable workspace (`workspace_id`) |
| `apron_workspace_import` | Available — copy a durable workspace → active seat work dir (`workspace_id`) |
| `computer_observe` | Available — phone only: PNG image content block + text JSON with the trimmed UIAutomator `elements` / `geometry` (base64 image omitted from text); desktop seats return a clear phone-only error. Optional `max_elements` (1..500) |
| `computer_long_press`, `computer_swipe`, `computer_launch` | Available — phone actions: long-press at `(x, y)`, swipe `(x1, y1)` → `(x2, y2)` with optional `duration_ms` (1..10000), launch by `package` and/or `uri` |

Long waits (`apron_wait_workspace`, and `apron_lease` while it waits on a workspace import) emit MCP `notifications/progress` updates when the host sends a `progressToken`; without one they are skipped. `apron_reset` requires an active lease and keeps it held.

## Troubleshooting

- **`401` / `403` from the gateway** — check `COMPUTER_API_TOKEN` (and `COMPUTER_GATEWAY_URL`); tokens are Bearer-only, never passed as CLI flags or in URLs. Restart the host after changing env vars.
- **`preserve_state` rejected** — it is desktop-only and requires `workspace_id` (`preserve_state_requires_workspace` / `preserve_state_phone_unsupported`).
- **First screenshot blank / Firefox not ready** — desktop Firefox starts lazily on a fresh lease (~2–5 s); take a screenshot after a short pause or retry the action.
- **Host still behaves like an older version** — MCP tools are loaded when the host process starts; restart pi / reconnect MCP after upgrading `@useapron/mcp` (check with `apron_version`).
- **`vnc_url` shows as a dead link after park** — parked URLs omit `token`/`expires_at` because the per-lease view token is revoked on park; `apron_acquire` returns a fresh tokenized URL.
- **Tools missing from the host** — some adapters (pi) discover MCP tools lazily; use `tool_search` or enable eager tool loading in the host adapter.

## Development

```bash
cd packages/mcp && npm install
npm test && npm run typecheck && npm run build
```

The package depends on the published `@useapron/client` `^0.1.8`; release steps: [`docs/release.md`](../../docs/release.md).

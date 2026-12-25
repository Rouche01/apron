# `@useapron/mcp`

MCP stdio server for Apron: lets MCP hosts (pi, Cursor, Claude Desktop) lease and drive seats through `@useapron/client`.

| | |
|--|--|
| **Status** | **Scaffold** — boots the stdio MCP server and exposes `apron_version` only; lifecycle / observe / act / workspace tools are coming |
| **Depends on** | [`@useapron/client`](../client) (`file:../client` until client 0.1.5 is on npm) + `@modelcontextprotocol/sdk` `^1` |
| **Transport** | stdio — JSON-RPC on stdout, logs on stderr only |
| **Inference** | Out of scope — the host owns the model; this process never calls an LLM |
| **Contract** | [`docs/v1.md`](../../docs/v1.md) (gateway `/v1` stays the source of truth) |
| **License** | Apache-2.0 |

## Install

Node 22+ recommended (package `engines`: Node 18+).

Registry install via `npx` (once published):

```bash
COMPUTER_GATEWAY_URL=http://localhost:9000 \
COMPUTER_API_TOKEN=dev-token \
  npx -y @useapron/mcp
```

Until it is published, build a checkout and point hosts at the built binary:

```bash
cd packages/client && npm install && npm run build
cd ../mcp && npm install && npm run build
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
| `APRON_STATE_DIR` | Directory for persisted parked-session state (default `~/.apron/mcp`) |

## Tools

Most tools are not implemented yet. See `.pi/plans/apron-mcp-server.md` for the full surface.

| Tool | Status |
|------|--------|
| `apron_version` | Available — reports server name/version and configured gateway URL (no network call) |
| `apron_lease`, `apron_heartbeat`, `apron_park`, `apron_acquire`, `apron_recycle`, `apron_status` | Coming |
| `computer_screenshot`, `computer_click`, `computer_type`, `computer_key`, `computer_scroll`, … | Coming |
| `computer_utility`, `computer_observe`, phone actions (`computer_swipe`, `computer_long_press`, `computer_launch`) | Coming |
| `apron_workspace_create/list/get/fork/export/import`, `apron_wait_workspace` | Coming |

## Development

```bash
cd packages/client && npm install && npm run build   # types for the local file: dependency
cd ../mcp && npm install
npm test && npm run typecheck && npm run build
```

Before publishing, switch `@useapron/client` to `^0.1.5` from npm (see [`docs/release.md`](../../docs/release.md)).

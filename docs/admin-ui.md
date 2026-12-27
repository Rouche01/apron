# Admin UI (`/admin`)

Gateway-embedded **read-only** dashboard for day-to-day Apron ops: seats & leases, workspaces & artifacts, and recordings. It is plain HTML/CSS/JS (`gateway/admin/`), served same-origin by the gateway — no npm deps, no build step, no third-party scripts or fonts, no CDN, no LLM/inference.

## Open it

```bash
docker compose up --build -d
# then open:
#   http://localhost:9000/admin
```

- Use the gateway origin you already call (`GATEWAY_PUBLIC_BASE` behind Caddy on hosted/self-host).
- Paste a Bearer token into the sign-in panel: `COMPUTER_API_TOKEN` (ops key — sees everything) or a tenant API key (scoped to that tenant's seats, workspaces, and recordings by the gateway's `/v1` auth checks).
- The shell itself contains **no data and no token**. `/admin`, `/admin/app.js`, and `/admin/styles.css` are safe to serve publicly; everything sensitive comes from authenticated `/v1` calls.
- API references stay available at [`/docs`](http://localhost:9000/docs) and `/openapi.json` (linked from the UI header and Overview).

## Token model (same-origin only)

- The login panel asks **only** for the Bearer token. There is no gateway base-URL field: every request is a relative `/v1/...` call to the same origin. No CORS is configured or needed.
- The token is stored in the browser tab's `sessionStorage` (key `apron.admin.token`). It is cleared on **Sign out** and when the tab closes.
- Every request sends `Authorization: Bearer <token>`. The token is never placed in a URL, query string, cookie, or server-side session; neither the UI nor the gateway logs it.
- A `401`, `403`, or network failure shows a banner; stale/invalid stored tokens can be cleared with **Sign out**.
- The UI never bypasses `/v1`: tenant scoping, seat allowlists, recording/workspace ownership, and rate limits are the same as for any API client. Ops tokens see all seats/workspaces/recordings — keep them with operators.

## Phase A scope (read-only)

No mutations in this phase — no fork/delete workspace, recycle/park session, or watch-control arm buttons. Use the HTTP API ([docs/v1.md](v1.md)) for those. Sections:

| Section | Route | Reads | Notes |
|---------|-------|-------|-------|
| **Overview** | `#/overview` | `GET /health`, `GET /ready`, `GET /v1/seats?device_status=0` | `/health` and `/ready` are labeled **global gateway health** (not token-scoped). Seat counts and active leases are computed from the **token-filtered `seats` array**, never the top-level global pool totals. Shows lease expiry + remaining at load. |
| **Seats** | `#/seats` | `GET /v1/seats?device_status=0` on load/Refresh; `?device_status=1` only via **Probe phone devices** | Table: id, kind, state, session/agent/job, expiry, phone fields (`bound_serial`, provider, device_*), desktop expiry fields (`vnc_token_expires_at`, `vnc_control_code_expires_at`, `vnc_control_until`), and `vnc_url` **masked by default** with Reveal / Copy / Open. No workspace column (durable workspaces own their own tab; a workspace can attach to different seats across leases). |
| **Workspaces** | `#/workspaces`, `#/workspaces/<id>` | `GET /v1/workspaces`, `GET /v1/workspaces/{id}`, `GET /v1/workspaces/{id}/artifacts`, artifact raw bytes | List is capped at the API default 100 newest workspaces (use `?limit=` up to 1000 on the API for more). Detail shows `seat_state` **metadata only** and an artifacts table with **Download** (authenticated `fetch` → Blob → anchor download; each nested path segment is URL-encoded while `/` is preserved; filename set in JS). `.seat-state/...` is never listed or fetched. |
| **Recordings** | `#/recordings`, `#/recordings/<id>` | `GET /v1/recordings`, `GET /v1/recordings/{id}`, `GET …/frames/{name}`, `GET …/video?segment=N` | Manifest `{meta, events, video}`. Frames come from `event.frame` (e.g. `frames/000001.png`) with Blob thumbnails + Download. Video has a **segment selector** from `video.segments[]` (`GET …/video?segment=N`, default latest) with duration/size/fps and `<video controls>` playback from a Blob URL. Collapsible manifest JSON (`<details><pre>`). |

Every view has a **Refresh** button. There is no background polling (nothing calls `?device_status=1` unless you press **Probe phone devices**).

## Disable it

`ADMIN_UI` is read per request; default is enabled.

```bash
# .env or gateway environment: disables the static shell entirely
ADMIN_UI=0        # also accepts false / off (case-insensitive)
```

When disabled, `/admin`, `/admin/`, and `/admin/<asset>` return **404**. Compose forwards `ADMIN_UI: ${ADMIN_UI:-1}` to the gateway. `Dockerfile.gateway` copies `gateway/` (including `gateway/admin/`) automatically.

## Security notes

- **Static shell, no data.** `gateway/admin/index.html` has no token, inventory, tenant, or seat data. `/admin/*` only serves an exact whitelist: `index.html`, `app.js`, `styles.css`. Traversal attempts (`..`, encoded slashes/dots, backslashes, multi-segment paths, unknown files) return 404. `_ADMIN_DIR` containment is checked before any `FileResponse`.
- **Headers on every `/admin*` 200 response:**
  - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`
  - `Referrer-Policy: no-referrer`
  - `Cache-Control: no-store`
  - `X-Content-Type-Options: nosniff`
- **No inline code.** CSP forbids inline `<script>`, `<style>`, `style="..."` attributes, and inline event handlers. `index.html` loads only `/admin/styles.css` and `/admin/app.js`. `media-src 'self' blob:` is required for Blob `<video>` playback; `img-src 'self' blob:` for Blob frame thumbnails.
- **XSS discipline.** The main risk is script injection stealing the token from `sessionStorage`. The UI never uses `innerHTML`, `outerHTML`, `insertAdjacentHTML`, or `document.write`. All API values are inserted with `textContent`/DOM builders. URLs are validated to `http:`/`https:` before becoming an `href` or `window.open` target; outbound links use `target="_blank"` + `rel="noopener noreferrer"`. Long labels/paths wrap rather than truncate or inject.
- **`vnc_url` is masked.** Only the origin + path (+ `?…`/`#…` when present) is shown by default, because a leased desktop `vnc_url` carries a per-lease view `token`. **Reveal** shows the full URL, **Copy** copies it (with feedback), and **Open** is only available for valid `http:`/`https:` URLs. Treat revealed links as secrets.
- **`.seat-state` never served.** Workspace `seat_state` is shown as metadata (`file`, `bytes`, `sha256`, `partial`, `format_version`, `created_at`) only; the snapshot blob stays server-side and artifact routes 404 reserved `.seat-state/...` paths. The UI also refuses to fetch any `.seat-state` path before building a request.
- **Artifacts/frames/video go through Bearer fetch → Blob.** No token is put in a download/image/video URL. The browser fetches with the `Authorization` header, creates an object URL, and revokes it on view change / after download.
- **Memory caveat.** Artifact downloads and video segments are read fully into a Blob (the API has no Range streaming); large artifacts (up to `WORKSPACE_MAX_BYTES`) or long video segments can use significant browser memory. Frame thumbnails load in small batches.
- **Scope by token.** Tenant keys see only their tenant's seats/workspaces/recordings through `/v1`; ops keys see all. There is no UI-side RBAC beyond the gateway token checks. Browser sessionStorage is per-tab; shared browser profiles remain an XSS/host-compromise risk — treat operator workstations accordingly and keep the CSP intact (no third-party scripts, no inline additions).
- **Hosted hardening.** The shell is public/no-data, but optional Caddy auth / IP allowlisting is still compatible (see [hosted-security.md](hosted-security.md)). Set `ADMIN_UI=0` if you do not want the UI exposed at all.

## Files

| Path | Role |
|------|------|
| `gateway/admin/index.html` | Static shell (login panel, nav, sections host; no data) |
| `gateway/admin/app.js` | Vanilla JS: token/sessionStorage, hash router, API reads, Blob downloads |
| `gateway/admin/styles.css` | Light/dark responsive styles (`prefers-color-scheme`, no external assets) |
| `gateway/app.py` | `/admin` + `/admin/` + whitelisted assets, CSP/no-store headers, `ADMIN_UI` toggle |
| `gateway/test_admin_ui.py` | Serving, headers, traversal, `ADMIN_UI=0`, no-secret shell, non-shadowing tests |

## Manual smoke (read-only)

1. `docker compose up --build -d`, open `http://localhost:9000/admin` → login panel.
2. Paste a valid token → Overview shows `/health`, `/ready` (labeled global), visible-seat counts, active leases.
3. Seats: table renders; `vnc_url` masked; Reveal/Copy/Open work; optionally click **Probe phone devices**.
4. Create a workspace with an artifact via API (or lease with `workspace_id`), open Workspaces → detail → Download (Blob download works; `.seat-state` shows metadata only).
5. Open a recording → frames render as thumbnails; select video segments and play; open the manifest JSON.
6. Sign out → token cleared from `sessionStorage`; reload shows the login panel.
7. Set `ADMIN_UI=0` and recreate the gateway → `/admin` returns 404; `/v1` and `/health` unchanged.

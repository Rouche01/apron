# Admin UI (`/admin`)

**Scope boundary:** `/admin` is the **internal operator console** for hosted ops and self-host operators — not the customer-facing hosted web app (that lives in `apron-web`). No customer accounts/signup/billing portal/tenant CRUD UI here; see [`docs/boundaries.md`](boundaries.md).

Gateway-embedded dashboard for day-to-day Apron ops: seats & leases, workspaces & artifacts, recordings, read-only effective system settings, plus **guarded actions** (workspace create/fork/delete, session recycle, watch-control arm/disable). It is plain HTML/CSS/JS (`gateway/admin/`), served same-origin by the gateway — no npm deps, no build step, no third-party scripts or fonts, no CDN, no LLM/inference.

## Open it

```bash
docker compose up --build -d
# then open:
#   http://localhost:9000/admin
```

- Use the gateway origin you already call (`GATEWAY_PUBLIC_BASE` behind Caddy on hosted/self-host).
- Paste a Bearer token into the sign-in panel: `COMPUTER_API_TOKEN` (ops key — sees everything) or a tenant API key (scoped by the gateway's `/v1` auth checks: shared-pool PAYG tenants see the pool; allowlist tenants see only their `seat_ids`; own workspaces, sessions, and recordings).
- The shell itself contains **no data and no token**. `/admin`, `/admin/app.js`, and `/admin/styles.css` are safe to serve publicly; everything sensitive comes from authenticated `/v1` calls.
- API references stay available at [`/docs`](http://localhost:9000/docs) and `/openapi.json` (linked from the sidebar and the Overview Gateway card).

## Token model (same-origin only)

- The login panel asks **only** for the Bearer token. There is no gateway base-URL field: every request is a relative `/v1/...` call to the same origin. No CORS is configured or needed.
- The token is stored in the browser tab's `sessionStorage` (key `apron.admin.token`). It is cleared on **Sign out** and when the tab closes.
- Every request sends `Authorization: Bearer <token>`. The token is never placed in a URL, query string, cookie, or server-side session; neither the UI nor the gateway logs it.
- A `401`, `403`, or network failure shows a banner; stale/invalid stored tokens can be cleared with **Sign out**.
- The UI never bypasses `/v1`: reads and guarded actions use the same routes, tenant scoping (shared-pool PAYG entitlement or optional `seat_ids` allowlist), recording/workspace ownership, and hosted tenant rate limits as any API client. Tenant keys can read/act only on their own sessions/workspaces/recordings; the ops token sees and can act on everything and bypasses per-tenant abuse rate limits — keep ops tokens with operators. No separate CSRF token is needed because the Bearer header is not ambient (no cookie auth).

## Read views (Phase A) and guarded actions (Phase B)

Read views are read-only; mutations are limited to the guarded actions below (all existing `/v1` endpoints, no new API surface). Sections:

| Section | Route | Reads | Notes |
|---------|-------|-------|-------|
| **Overview** | `#/overview` | `GET /health`, `GET /ready`, `GET /v1/seats?device_status=0`, `GET /v1/workspaces`, `GET /v1/recordings` | Global health pills are labeled **global** (`Gateway healthy (global)`, `Ready (global)`); `/health` and `/ready` are not token-scoped. Stat cards show **Visible seats** (desktop/phone/free/leased/parked), **Active leases**, **Workspaces**, and **Recordings** counts. Seat counts and active leases are computed from the **token-filtered `seats` array**, never the top-level global pool totals. Active leases include expiry + remaining at load and an **Open watch** link when a valid `http:`/`https:` `vnc_url` is present. |
| **Seats** | `#/seats` | `GET /v1/seats?device_status=0` on load/Refresh; `?device_status=1` only via **Probe phone devices** | Table columns: Seat, Kind, State, Session / Agent / Job, Expires, Watch, Actions. State shows the lease badge plus an armed/active control badge (`Control armed · expires HH:MM` / `Control active until HH:MM`). **Actions** has guarded session actions (`—` for seats without `session_id`); seat details (phone `bound_serial`, provider, device_*; desktop `vnc_token_expires_at`, `vnc_control_code_expires_at`, `vnc_control_until`) are in a collapsible Seat details block. `vnc_url` is **masked by default** with Reveal / Copy / Open. No workspace column (durable workspaces own their own tab; a workspace can attach to different seats across leases). |
| **Workspaces** | `#/workspaces`, `#/workspaces/<id>` | `GET /v1/workspaces`, `GET /v1/workspaces/{id}`, `GET /v1/workspaces/{id}/artifacts`, artifact raw bytes | List is capped at the API default 100 newest workspaces (use `?limit=` up to 1000 on the API for more); rows are clickable and the empty state notes creating one via `POST /v1/workspaces` or MCP `apron_workspace_create` (no dead CTA). Detail has a metadata strip, **Fork workspace** in the header actions, `seat_state` **metadata only**, an artifacts table with **Download** (authenticated `fetch` → Blob → anchor download; each nested path segment is URL-encoded while `/` is preserved; filename set in JS; large-file warning above 64 MiB), and a **Danger zone** card with only **Delete workspace**. `.seat-state/...` is never listed or fetched. |
| **Recordings** | `#/recordings`, `#/recordings/<id>` | `GET /v1/recordings`, `GET /v1/recordings/{id}`, `GET …/frames/{name}`, `GET …/video?segment=N` | List shows kind, recording id, job, event count, video badge, created, and chevron. Detail has a metadata strip, frames from `event.frame` (e.g. `frames/000001.png`) with Blob thumbnails + Download, and video with a **segment selector** built only from real `video.segments[]` entries (`GET …/video?segment=N`, default latest) with duration/size/fps and `<video controls>` playback from a Blob URL (no-video / no-frames / error states). Collapsible manifest JSON scrolls horizontally. No recording actions (the API has no delete endpoint). |
| **System** | `#/system` | `GET /v1/system-info` | **Read-only, ops-only** effective gateway configuration. All labels, keys, descriptions, values, badges (lifecycle/configured), and notes come from the API response — the static shell has no env-key or URL literals. Tenant keys get a friendly **403** panel (“System settings require an ops token.”); other errors show the standard error panel + Retry. The only input is the read-only **Filter settings** search; no toggles, save buttons, or setting edits. See **System tab** below. |

The top bar always has a **Refresh** button plus the global health context; detail views also include a Refresh action. There is no background polling (nothing calls `?device_status=1` unless you press **Probe phone devices**).

## System tab (`#/system`)

Read-only view of effective gateway configuration for operators (hosted ops and self-host). It calls `GET /v1/system-info` and renders whatever groups/settings/notes the API returns.

- **Ops-only.** The endpoint requires an ops token. With a tenant-scoped API key, the 403 is caught and the view shows a friendly panel — **“System settings require an ops token.”** — with no raw error dump or leaked settings. With hosted tenancy enabled, the ops token is `COMPUTER_API_TOKEN`; if that is unset every caller gets 403. Network/401/other errors use the standard error panel + **Retry**.
- **API-driven.** Group labels, setting labels, env keys, descriptions, values, lifecycle badges (`Restart required`/`Live`), secret/configured pills, and the collapsible **Configuration notes** details are all rendered from the JSON response. The static shell contains no setting names or environment literals; links are only relative `/docs` and `/openapi.json`.
- **Filter.** The **Filter settings** input narrows rows client-side over API-provided label, key, description, value, and unit (no API call), hides non-matching rows/groups/index entries, updates the match count, and shows `No settings match.` when nothing matches; matching groups open automatically while filtering and collapse back to your chosen state when cleared.
- **Layout.** A sticky **group index** (group label + setting count, active state follows selection/scroll; horizontal chips at `<= 900px`) sits beside a single-column stack of **collapsible group cards** (`<details>`/`<summary>` with chevron; Expand all / Collapse all in the toolbar; all expanded by default). Each row shows the label (bold), env key (mono), description, formatted value (booleans `true`/`false`, numbers/strings as returned, `—` when empty; optional unit), and a **Copy** button only for entries the API marks `copyable: true` (public URLs, Stripe price ids) with tooltip/title + clipboard feedback; other values remain selectable with a title tooltip. Values and keys never split mid-token at desktop widths (nowrap + ellipsis, full value in the title/copy); narrow layouts stack the row and allow safe wrapping. The toolbar shows group/setting/live/restart counts (or `N of M settings match` when filtering).
- **Secrets and configured-only entries.** `value_kind: "secret"` rows never receive a value — they show `—` plus a `configured` (ok) or `unset` (neutral) pill. `value_kind: "configured"` rows (paths, identifiers, internal infra URLs) show `—` plus `configured` / `not configured`. Both still carry lifecycle badges. (`source`/`default` is still returned by the API for tooling, but the UI does not show an env/default badge — it is low value in a read-only view.)
- **Notes & details.** `data.notes` sit in a collapsed-by-default **Configuration notes** disclosure above the toolbar (expanded shows the notes list; no count pill). The API still returns `service`/`generated_at` for tooling, but the UI does not display them. API reference links stay in the sidebar (`/docs`, `/openapi.json`) rather than repeating at the bottom of the page. There is no large Notes card hanging at the bottom.
- **States.** Loading skeleton while fetching; error panel + Retry for non-403 errors; ops-token 403 panel for tenant keys; empty filter result; empty state if the API returns no groups. Refresh re-fetches; there is no auto-polling.
- **No editing.** There is no settings store, save button, or env/Compose editing — `.env`/Compose + gateway restart remain the control plane (see [`boundaries.md`](boundaries.md); the boundaries doc is not linked from the UI because the gateway does not serve it).

## Layout, theme, and responsive

- **Sidebar app shell:** 232px left sidebar with the Apron mark/wordmark, hash routes (`#/overview`, `#/seats`, `#/workspaces`, `#/recordings`, `#/system`) with active state, a divider, **API docs** (`/docs`) + **OpenAPI** (`/openapi.json`), and a bottom block showing the live origin (`This origin`) plus `Token active · Sign out`.
- **Top bar:** page title/breadcrumb, global health context pills (labeled global), and Refresh.
- **Computer Blue tokens (light + dark):** `styles.css` defines semantic custom properties for surfaces, text, borders, primary/destructive actions, and status pills. Dark mode follows `prefers-color-scheme: dark`.
- **Responsive (`<= 900px`):** the sidebar collapses into a top bar with wrapping nav; tables become stacked cards (each cell carries its column label); modals and forms fit the viewport; long IDs/URLs wrap cleanly; the System group index becomes horizontal chips, the toolbar stacks, and setting rows stack. Applies to every view (Overview, Seats, Workspaces list/detail, Recordings list/detail, System, Sign in, and modals).

## Guarded actions

Each action opens a modal showing the target and consequence, disables its buttons while the request is pending, shows the gateway error `detail` on failure, and refreshes affected data on success. Actions are only on the Workspaces page/detail and seat rows — there are no bulk destructive actions and no raw API console. **Park** is intentionally not exposed in the UI (use the API); recording actions do not exist. Seats without a `session_id` stay read-only.

| Action | Where | Request | Confirm / result |
|--------|-------|---------|------------------|
| **Create workspace** | Workspaces → page header **Create workspace** or empty-state **Create workspace** | `POST /v1/workspaces` with `{label}` (or `{}` when the optional label is empty) | Modal has an optional label field (placeholder `e.g. hn-research`, human-friendly; id generated and durable). Success navigates to the new workspace detail (`#/workspaces/<id>`) with a `Workspace <id> created.` banner; the new workspace starts empty (no artifacts, no seat-state snapshot). Errors 400 / 429 rate limited shown in the modal; label kept for retry. |
| **Fork workspace** | Workspace detail → **Fork workspace** | `POST /v1/workspaces/{id}/fork` with `{label}` (or `{}` when the optional label is empty) | Modal notes that all artifacts **and** the `seat-state` profile snapshot blob are eagerly copied to a new workspace (original unchanged). Success navigates to the new workspace id (`meta.id`) with a banner; 404 / 413 (quota) / 400 errors shown in the modal. |
| **Delete workspace** | Workspace detail → **Danger zone** → **Delete workspace** | `DELETE /v1/workspaces/{id}` | Modal warns that artifacts, the `seat-state` snapshot blob, and TTL cleanup are gone and deletion is **irreversible**. Confirm stays disabled until the user types the exact workspace id (muted placeholder + helper, then an `id matches` indicator); there is no form submit (Enter cannot bypass it), and focus defaults to **Cancel**. Success navigates to the workspaces list with a banner; errors (404 already deleted, 413, etc.) shown in the modal. |
| **Recycle session** | Seats → **Actions** → **Recycle session** (any seat with `session_id`) | `POST /v1/sessions/{id}/recycle` with body `{}` — **no `preserve_state` override** is sent | Modal warns that recycling hard-wipes the worker profile, finalizes recordings/video, revokes the watch token/armed control, and frees the seat now; durable workspaces survive. If `preserve_state` is enabled for the lease, an export is attempted and the result summary shows `recycled`, `seat_state_exported` and `seat_state_error` (or “not attempted”). Seats refresh after success; 404 shown in the modal. |
| **Arm watch-control** | Seats → **Actions** → **Arm watch-control** (desktop seats, `state=leased` only) | `POST /v1/sessions/{id}/watch-control` with `{enabled: true, ttl_sec: N}` (`N` default 300, validated client-side to whole seconds 30–3600) | Modal explains arming does **not** enable interaction. On success the dialog becomes a **one-time control code** box showing `control_code`, `expires_at`, `code_expires_at`, `ttl_sec`, a **Copy code** button, and a “shown once” warning telling the operator to enter it in the Watch overlay's Take control. **View-only stays the default until the code is entered.** The code is never stored in `sessionStorage`/`localStorage`, URLs/hashes, or logs, and is cleared from the DOM when the dialog closes or the view changes. Errors 400 (desktop-only) / 404 / 502 (`watch_control_push_failed`) shown in the modal. |
| **Disable watch-control** | Seats → **Actions** → **Disable watch-control** (leased desktop; enabled when `vnc_control_code_expires_at` or `vnc_control_until` is set on the row) | `POST /v1/sessions/{id}/watch-control` with `{enabled: false}` | Confirmation modal notes armed/active control is revoked and the overlay reverts to view-only (the lease and its view token are not ended). Success closes the modal, refreshes seats, and shows an info banner; errors shown in the modal. |

The Seats detail column displays `vnc_control_code_expires_at` (“control code expires”) and `vnc_control_until` (“control until”) from the seat row; no token or control code value is ever shown from previous actions.

## Disable it

`ADMIN_UI` is read per request; default is enabled. Disabling the UI removes the read views **and** all guarded actions (they only exist in this static shell).

```bash
# .env or gateway environment: disables the static shell entirely
ADMIN_UI=0        # also accepts false / off (case-insensitive)
```

When disabled, `/admin`, `/admin/`, and `/admin/<asset>` return **404** (the API endpoint `GET /v1/system-info` remains available to ops tokens). Compose forwards `ADMIN_UI: ${ADMIN_UI:-1}` to the gateway. `Dockerfile.gateway` copies `gateway/` (including `gateway/admin/`) automatically.

## Security notes

- **Static shell, no data.** `gateway/admin/index.html` has no token, inventory, tenant, or seat data. `/admin/*` only serves an exact whitelist: `index.html`, `app.js`, `styles.css`. Traversal attempts (`..`, encoded slashes/dots, backslashes, multi-segment paths, unknown files) return 404. `_ADMIN_DIR` containment is checked before any `FileResponse`.
- **Headers on every `/admin*` 200 response:**
  - `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`
  - `Referrer-Policy: no-referrer`
  - `Cache-Control: no-store`
  - `X-Content-Type-Options: nosniff`
- **No inline code.** CSP forbids inline `<script>`, `<style>`, `style="..."` attributes, and inline event handlers. `index.html` loads only `/admin/styles.css` and `/admin/app.js`. `media-src 'self' blob:` is required for Blob `<video>` playback; `img-src 'self' blob:` for Blob frame thumbnails.
- **XSS discipline.** The main risk is script injection stealing the token from `sessionStorage`. The UI never uses HTML string injection (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`). All API values — including error `detail` strings/objects in action modals — are inserted with `textContent`/DOM builders. URLs are validated to `http:`/`https:` before becoming an `href` or `window.open` target; outbound links use `target="_blank"` + `rel="noopener noreferrer"`. Long labels/paths wrap rather than truncate or inject.
- **`vnc_url` is masked.** Only the origin + path (+ `?…`/`#…` when present) is shown by default, because a leased desktop `vnc_url` carries a per-lease view `token`. **Reveal** shows the full URL, **Copy** copies it (with feedback), and **Open** is only available for valid `http:`/`https:` URLs. Treat revealed links as secrets.
- **`.seat-state` never served.** Workspace `seat_state` is shown as metadata (`file`, `bytes`, `sha256`, `partial`, `format_version`, `created_at`) only; the snapshot blob stays server-side and artifact routes 404 reserved `.seat-state/...` paths. The UI also refuses to fetch any `.seat-state` path before building a request.
- **Artifacts/frames/video go through Bearer fetch → Blob.** No token is put in a download/image/video URL. The browser fetches with the `Authorization` header, creates an object URL, and revokes it on view change / after download.
- **Memory caveat.** Artifact downloads and video segments are read fully into a Blob (the API has no Range streaming); large artifacts (up to `WORKSPACE_MAX_BYTES`) or long video segments can use significant browser memory. Frame thumbnails load in small batches.
- **Guarded action safety.** Destructive dialogs require an explicit button click: Recycle and Disable focus **Cancel** by default; Delete stays disabled until the exact workspace id is typed and has no form submit (Enter cannot confirm). While a request is pending the confirm/cancel buttons are disabled and Escape/backdrop close is suppressed. API errors show the gateway `detail` inside the modal; modal contents are cleared from the DOM on close/navigation, focus returns to the trigger, and Escape/backdrop close the dialog when idle.
- **One-time control code.** `control_code` is rendered only in the arm-result dialog (`textContent`, shown once), is never written to `sessionStorage`/`localStorage`, URL/hash, or logs, and is wiped from the DOM when the modal closes or the route changes. Closing the dialog discards it; re-arm to issue a new code. View-only remains the default until the human enters the code in the Watch overlay.
- **Scope by token.** Tenant keys see (and can act on) only their tenant's seats/workspaces/recordings/sessions through `/v1`; ops keys see and can act on everything and bypass per-tenant abuse rate limits. There is no UI-side RBAC beyond the gateway token checks. Browser sessionStorage is per-tab; shared browser profiles remain an XSS/host-compromise risk — treat operator workstations accordingly and keep the CSP intact (no third-party scripts, no inline additions).
- **Hosted hardening.** The shell is public/no-data, but optional Caddy auth / IP allowlisting is still compatible (see [hosted-security.md](hosted-security.md)). Set `ADMIN_UI=0` if you do not want the UI exposed at all.

## Files

| Path | Role |
|------|------|
| `gateway/admin/index.html` | Static shell (login panel, nav, sections host, empty `<dialog>` modal host; no data) |
| `gateway/admin/app.js` | Vanilla JS: token/sessionStorage, hash router, API reads, read-only System view (API-driven groups/filter/copy/403 panel), Blob downloads, modal dialogs + guarded actions (fork/delete workspace, recycle session, watch-control arm/disable, one-time code display) |
| `gateway/admin/styles.css` | Light/dark responsive styles (`prefers-color-scheme`, no external assets), including System index/collapsible cards/rows/badges |
| `gateway/app.py` | `/admin` + `/admin/` + whitelisted assets, CSP/no-store headers, `ADMIN_UI` toggle, `GET /v1/system-info` route |
| `gateway/system_info.py` · `system_info_groups.py` | Curated read-only allowlist + builder for `GET /v1/system-info` (secrets configured/unset only) |
| `gateway/tests/test_admin_ui.py` | Serving, headers, traversal, `ADMIN_UI=0`, no-secret shell, static JS safety checks (incl. System tab markers), non-shadowing tests |
| `gateway/tests/test_system_info.py` | `/v1/system-info` ops auth/403, redaction, source/default, restart flags, dynamic vs startup, `ADMIN_UI=0` |

## Manual smoke (read views + actions)

1. `docker compose up --build -d`, open `http://localhost:9000/admin` → login panel.
2. Paste a valid token → Overview shows `/health`, `/ready` (labeled global), visible-seat counts, active leases.
3. Seats: table renders; `vnc_url` masked; Reveal/Copy/Open work; optionally click **Probe phone devices**.
4. Create a workspace with an artifact via API (or lease with `workspace_id`), open Workspaces → detail → Download (Blob download works; `.seat-state` shows metadata only).
5. Open a recording → frames render as thumbnails; select video segments and play; open the manifest JSON.
6. **Fork** a scratch workspace (empty and labeled) → lands on the new workspace detail with a banner; artifacts + `seat-state` metadata copied.
7. **Delete** a scratch workspace: confirm stays disabled until the exact id is typed; success returns to Workspaces with a banner; check errors (wrong id stays blocked; deleting twice shows 404 in the modal).
8. Lease a desktop seat (or use an existing lease), Seats → **Recycle session** → confirm: result modal shows a Recycled badge + `recycled` / snapshot (`Exported (seat_state_exported: true)` or error / not attempted) and seats refresh.
9. On a leased desktop seat, **Arm watch-control** (try an invalid TTL then 300) → one-time code dialog shows code + expiries + Copy; close and confirm the code is gone; optionally enter it in the Watch overlay's Take control to verify interaction, then **Disable watch-control** → overlay returns to view-only and seats refresh.
10. Open **System** (`#/system`) with the ops token: intro, collapsed **Configuration notes** disclosure (expands to the notes list), toolbar (filter + counts + Expand/Collapse all), sticky group index, and collapsible group cards render every setting from `GET /v1/system-info` (value, copy button on API-marked copyable entries, `Restart required`/`Live`, secret `configured`/`unset`, configured-only `—` + pill); clicking the index jumps/expands. Filter (label/key/description fragment) hides non-matching rows/groups/index entries, opens matching groups, updates the count, and shows `No settings match.` on an empty result; clearing restores your collapsed state. Check copy feedback/tooltips, collapse/expand, About disclosure, dark mode, and ~390px (index chips, stacked rows). Confirm no secret values appear in the page or network response.
11. Sign out and sign in with a tenant API key (tenancy enabled) → System shows the friendly **“System settings require an ops token.”** panel (no raw 403 dump).
12. Sign out (sidebar `Token active · Sign out`) → token cleared from `sessionStorage`; reload shows the centered sign-in card. Check dark mode (`prefers-color-scheme: dark`) and a narrow viewport (~390px): sidebar collapses, tables stack, modals fit.
13. Set `ADMIN_UI=0` and recreate the gateway → `/admin` returns 404 (reads + actions); `/v1` and `/health` unchanged (`GET /v1/system-info` still works with the ops token via the API).

# Release checklist

Maintainer steps for cutting **runtime** (`v*`), **client** (`client-v*`), or **seat** (`seat-v*`) releases. Versions on different tracks may diverge; that is fine. Do not rely on memory for tag ↔ `package.json` pins.

Public OSS hygiene (secrets, first public tag): [oss-launch.md](oss-launch.md). Narrative source of truth: [CHANGELOG.md](../CHANGELOG.md). Gateway contract freeze: [v1.md](v1.md).

## Tracks

| Track | Tag | What it triggers today | GitHub “Latest” |
|-------|-----|------------------------|-----------------|
| Runtime / OSS | `vX.Y.Z` (e.g. `v0.1.0`) | Annotated tag strangers can pin; CI on that commit. **No** automated GitHub Release yet (see [release mechanisms plan](../.cursor/plans/release_mechanisms.plan.md)) | When automation lands: **only** newest runtime `v*` |
| Client | `client-vX.Y.Z` | [`.github/workflows/publish-client.yml`](../.github/workflows/publish-client.yml) → npm Trusted Publisher for `@useapron/client` | No (planned: non-Latest GitHub Release) |
| Seat | `seat-vX.Y.Z` | [`.github/workflows/publish-seat.yml`](../.github/workflows/publish-seat.yml) → npm Trusted Publisher for `@useapron/seat` | No (planned: non-Latest GitHub Release) |
| MCP (future) | `mcp-vX.Y.Z` | Not shipped yet — [mcp_server.plan.md](../.cursor/plans/mcp_server.plan.md) | No |

**Order when client and seat both bump:** merge bumps on `main` → tag **`client-v*`** → wait for npm → point seat at the published `^X.Y.Z` (not `file:../client`) → tag **`seat-v*`**.

```text
main (green)
  ├─ tag vX.Y.Z              → pin runtime / Compose / docs
  ├─ tag client-vX.Y.Z       → npm @useapron/client
  └─ tag seat-vX.Y.Z         → npm @useapron/seat  (after client when both change)
```

---

## Shared prep

- [ ] `main` is green; changelog-worthy changes are merged
- [ ] Move bullets from [CHANGELOG.md](../CHANGELOG.md) **Unreleased** into the section for this cut (or leave Unreleased if only an npm patch with no runtime story)
- [ ] No secrets in the commit (`.env`, live tokens, private inventory)
- [ ] Tag from a commit that is on `origin/main` (or will be after you push)

One-time npm Trusted Publisher setup is documented in the headers of `publish-client.yml` / `publish-seat.yml` (OIDC; no long-lived `NPM_TOKEN`).

---

## Runtime (`vX.Y.Z`)

Pin for Compose / docs / “this OSS tree.” Not an npm publish.

### Checklist

- [ ] Decide SemVer for the **repo** (independent of client/seat package versions)
- [ ] Update [CHANGELOG.md](../CHANGELOG.md) for this tag
- [ ] Optional later: curated notes under `docs/releases/vX.Y.Z.md` (planned; not required until the runtime release workflow exists)
- [ ] Annotated tag and push:

```bash
git checkout main && git pull --ff-only origin main
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

- [ ] Confirm CI is green on the tagged commit
- [ ] Optional: create a GitHub Release by hand until automation lands

See also [oss-launch.md](oss-launch.md) for the first public tag.

---

## Client (`@useapron/client`)

Tag form: **`client-vX.Y.Z`** — must equal `packages/client/package.json` `"version"`.

### Checklist

- [ ] Set `version` in [`packages/client/package.json`](../packages/client/package.json)
- [ ] Refresh lockfile if needed: `cd packages/client && npm install`
- [ ] Update any docs that pin `@useapron/client@` (README / BINDING / package README)
- [ ] Merge to `main` and wait for CI
- [ ] Tag and push:

```bash
git checkout main && git pull --ff-only origin main
git tag client-vX.Y.Z
git push origin client-vX.Y.Z
```

- [ ] Confirm Actions: **Publish client** succeeded
- [ ] Confirm npm: `npm view @useapron/client version` → `X.Y.Z`

### Verify

```bash
npm view @useapron/client version
npm view @useapron/client@X.Y.Z dist-tags
```

---

## Seat (`@useapron/seat`)

Tag form: **`seat-vX.Y.Z`** — must equal `packages/seat/package.json` `"version"`.

Seat depends on `@useapron/client`. **Never publish** with `"@useapron/client": "file:../client"` (publish workflow refuses that). CI may use `file:../client` while dogfooding an unpublished client; switch to a registry range before tagging seat.

### Checklist

- [ ] Matching `@useapron/client` is **already on npm** (see Client above)
- [ ] In [`packages/seat/package.json`](../packages/seat/package.json): `"@useapron/client": "^X.Y.Z"` (not `file:../client`)
- [ ] Refresh lock from the registry: `cd packages/seat && rm -rf node_modules && npm install`
- [ ] Set seat `version` if needed; update package README pins
- [ ] Merge to `main` and wait for CI (seat job builds sibling client only when the lock still uses `file:`; registry installs use the published tarball)
- [ ] Tag and push:

```bash
git checkout main && git pull --ff-only origin main
git tag seat-vX.Y.Z
git push origin seat-vX.Y.Z
```

- [ ] Confirm Actions: **Publish seat** succeeded
- [ ] Confirm npm: `npm view @useapron/seat version` → `X.Y.Z`
- [ ] Confirm dependency: `npm view @useapron/seat@X.Y.Z dependencies`

### Next npm cut after utility bake-in

Versions already on `main`: client **0.1.3**, seat **0.1.3**. Suggested order:

1. Tag **`client-v0.1.3`** (no further bump required if `package.json` already says `0.1.3`)
2. PR: seat dependency `file:../client` → `^0.1.3`, refresh `package-lock.json`, merge
3. Tag **`seat-v0.1.3`**

---

## Planned (not required for the first client/seat tags)

These are tracked in [release_mechanisms.plan.md](../.cursor/plans/release_mechanisms.plan.md):

- Curated `docs/releases/<tag>.md` (+ optional `.name`) for runtime notes
- Workflow: `v*` → GitHub Release (**Latest**)
- After npm publish: GitHub Releases for `client-v*` / `seat-v*` with `make_latest: false`
- Optional `scripts/release-runtime.sh` / `scripts/release-npm.sh`

Until those land, use this doc + the existing publish workflows.

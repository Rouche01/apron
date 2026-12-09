# Release checklist

Maintainer steps for cutting **runtime** (`v*`), **client** (`client-v*`), or **seat** (`seat-v*`) releases. Versions on different tracks may diverge; that is fine. Do not rely on memory for tag ↔ `package.json` pins.

Public OSS hygiene (secrets, first public tag): [oss-launch.md](oss-launch.md). Narrative source of truth: [CHANGELOG.md](../CHANGELOG.md). Gateway contract freeze: [v1.md](v1.md).

## Tracks

| Track | Tag | What it triggers today | GitHub “Latest” |
|-------|-----|------------------------|-----------------|
| Runtime / OSS | `vX.Y.Z` (e.g. `v0.1.0`) | Annotated tag → [`.github/workflows/release.yml`](../.github/workflows/release.yml) GitHub Release (**Latest**). Requires [`docs/releases/vX.Y.Z.md`](releases/) on the tagged commit | **Yes** — newest runtime `v*` |
| Client | `client-vX.Y.Z` | [`.github/workflows/publish-client.yml`](../.github/workflows/publish-client.yml) → npm Trusted Publisher for `@useapron/client` **and** a GitHub Release (**not** Latest) | No |
| Seat | `seat-vX.Y.Z` | [`.github/workflows/publish-seat.yml`](../.github/workflows/publish-seat.yml) → npm Trusted Publisher for `@useapron/seat` **and** a GitHub Release (**not** Latest) | No |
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

Pin for Compose / docs / “this OSS tree.” Not an npm publish. Creates the GitHub Release marked **Latest**.

### Notes files (required before tag)

| File | Required? | Purpose |
|------|-----------|---------|
| [`docs/releases/vX.Y.Z.md`](releases/) | **yes** | Release body (start at `## Highlights`; no H1) |
| [`docs/releases/vX.Y.Z.name`](releases/) | no | One-line GitHub title (else the tag) |

See [releases/README.md](releases/README.md) and [`releases/_TEMPLATE.md`](releases/_TEMPLATE.md).

### Checklist

- [ ] Decide SemVer for the **repo** (independent of client/seat package versions)
- [ ] Update [CHANGELOG.md](../CHANGELOG.md) for this tag (move **Unreleased** bullets as needed)
- [ ] Commit `docs/releases/vX.Y.Z.md` (+ optional `.name`) on `main`
- [ ] Preferred (clean `origin/main`, notes on HEAD, dry-run first):

```bash
scripts/release-runtime.sh X.Y.Z --dry-run
scripts/release-runtime.sh X.Y.Z
```

Manual equivalent:

```bash
git checkout main && git pull --ff-only origin main
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

- [ ] Confirm Actions: **Release runtime** succeeded
- [ ] Confirm GitHub Releases: this `v*` is **Latest** (npm `client-v*` / `seat-v*` must not steal Latest)

See also [oss-launch.md](oss-launch.md) for the first public tag.

---

## Client (`@useapron/client`)

Tag form: **`client-vX.Y.Z`** — must equal `packages/client/package.json` `"version"`.

### Checklist

- [ ] Set `version` in [`packages/client/package.json`](../packages/client/package.json)
- [ ] Refresh lockfile if needed: `cd packages/client && npm install`
- [ ] Update any docs that pin `@useapron/client@` (README / BINDING / package README)
- [ ] Merge to `main` and wait for CI
- [ ] Preferred:

```bash
scripts/release-npm.sh client X.Y.Z --dry-run
scripts/release-npm.sh client X.Y.Z
```

Manual equivalent:

```bash
git checkout main && git pull --ff-only origin main
git tag client-vX.Y.Z
git push origin client-vX.Y.Z
```

- [ ] Confirm Actions: **Publish client** succeeded (npm **and** GitHub Release `Client X.Y.Z`, not Latest)
- [ ] Confirm npm: `npm view @useapron/client version` → `X.Y.Z`
- [ ] Confirm GitHub: Releases lists **Client X.Y.Z**; Latest badge stays on the newest runtime `v*`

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
- [ ] Preferred:

```bash
scripts/release-npm.sh seat X.Y.Z --dry-run
scripts/release-npm.sh seat X.Y.Z
```

Manual equivalent:

```bash
git checkout main && git pull --ff-only origin main
git tag seat-vX.Y.Z
git push origin seat-vX.Y.Z
```

- [ ] Confirm Actions: **Publish seat** succeeded (npm **and** GitHub Release `Seat X.Y.Z`, not Latest)
- [ ] Confirm npm: `npm view @useapron/seat version` → `X.Y.Z`
- [ ] Confirm dependency: `npm view @useapron/seat@X.Y.Z dependencies`
- [ ] Confirm GitHub: Releases lists **Seat X.Y.Z**; Latest badge stays on the newest runtime `v*`

### Next npm cut after utility bake-in

- Client **0.1.3** is on npm (`client-v0.1.3`).
- Seat **0.1.3** package version is ready; depend on `^0.1.3` from the registry (this PR), then:

```bash
scripts/release-npm.sh seat 0.1.3 --dry-run
scripts/release-npm.sh seat 0.1.3
```

Ensure `@useapron/seat` Trusted Publisher points at `publish-seat.yml` and is validated within 48h of creating the config.

Helper scripts: [`scripts/release-runtime.sh`](../scripts/release-runtime.sh), [`scripts/release-npm.sh`](../scripts/release-npm.sh).

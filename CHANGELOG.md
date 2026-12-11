# Changelog

## Unreleased

- Desktop worker: `SEAT_WORK_MAX_BYTES` (default 256 MiB) — fail-closed hot seat disk ceiling on utility `run` / seed; `/health` exposes `seat_work` usage
- Gateway: durable `/v1/workspaces` CRUD + eager fork (`WorkspaceStore`) + session `…/workspace/export` / `…/import` ↔ seat work; worker `/work` bundle APIs
- `@useapron/seat` **0.1.5**: pluggable `UtilityToolRanker` / `UtilityArgsFiller` (`createJev*` + `createHeuristic*` degraded); `rankUtilityTools` / `fillUtilityArgs`; `SeatStepRecord.utilityData`; utility-agent search → rank → describe → fill → run
- `@useapron/seat` **0.1.4**: `runSeatSession` facade (engine + lease + optional navigate + loop); re-exports `ComputerEngine` / `navigateToUrl`; loop `record` on lease

## [v0.2.0] — Utilities, packages 0.1.3, release tracks

- Desktop seat utilities: Kimoyo `POST …/utility` (`UTILITY_TOOLS=1`, `SEAT_WORK_DIR`); `@useapron/client` / `@useapron/seat` **0.1.3**; `computer_utility` schema; [`demos/utility_loop.py`](demos/utility_loop.py)
- Release tracks: [docs/release.md](docs/release.md), `docs/releases/`, runtime `v*` GitHub Release (Latest), npm `client-v*` / `seat-v*` non-Latest Releases, `scripts/release-*.sh`
- Phone: wireless pairing, seat/device status; Compose amd64 compatibility where needed
- Branding: Apron / `@useapron/*` docs and package names
- (Also on this tag, for hosted operators) billing / abuse / [docs/hosted-ops.md](docs/hosted-ops.md) — see release notes **Notes**

## [v0.1.0] — OSS launch

First public-oriented tag of **Apron** (formerly Computer Runtime).

- Desktop Compose golden path (gateway + two warm seats)
- Stable `/v1` lease / park / recycle / screenshot / action contract ([docs/v1.md](docs/v1.md))
- Opt-in session recording journals (`record: true` / `RECORD_SESSIONS_DEFAULT`) with `GET /v1/recordings`
- CI: gateway pool, provider, and recording unit tests
- Smoke: [`scripts/oss-smoke.sh`](scripts/oss-smoke.sh) · [docs/oss-smoke.md](docs/oss-smoke.md)

Phone / cloud / k3s burst remain advanced profiles ([docs/profiles.md](docs/profiles.md)).

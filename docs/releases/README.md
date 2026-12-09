# Release notes (`docs/releases/`)

Curated bodies for **runtime** GitHub Releases (`vX.Y.Z`). Required on `main` before you push the tag — [`.github/workflows/release.yml`](../../.github/workflows/release.yml) fails if the file is missing.

| File | Required? | Purpose |
|------|-----------|---------|
| `vX.Y.Z.md` | **yes** | Release body (start at `## Highlights`; no H1 — the title comes from `.name` or the tag) |
| `vX.Y.Z.name` | no | One-line GitHub release title |

Template: [`_TEMPLATE.md`](_TEMPLATE.md). Maintainer checklist: [../release.md](../release.md).

Narrative changelog (human-edited): [`../../CHANGELOG.md`](../../CHANGELOG.md). When cutting a runtime release, move **Unreleased** bullets into CHANGELOG and mirror the story here for the GitHub Release page.

npm tags (`client-v*` / `seat-v*`) use short notes generated in the publish workflows (GitHub Releases marked **not** Latest). They do not need files in this folder.

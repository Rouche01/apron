# `@useapron/seat`

Seat policy loop for Apron: lease → wait → observe → decide → act|utility → park.

| | |
|--|--|
| **Depends on** | [`@useapron/client`](../client) (`^0.1.4`) — still required as a package dependency (types + engine); happy-path apps can `import` from `@useapron/seat` only |
| **Inference** | Out of scope — inject a `SeatDecider` (LLM or scripted) |
| **Contract** | [`docs/v1.md`](../../docs/v1.md) · [`BINDING.md`](../../BINDING.md) §7 |
| **License** | Apache-2.0 |

## Layers

| Package | Role |
|---------|------|
| `@useapron/client` | Gateway HTTP — lease / screenshot / observe / action / utility / workspace / park |
| `@useapron/seat` | Session facade + shared loop — `runSeatSession`, `runSeatPolicyLoop`, timing, stuck guards |
| Your agent | `decide()` — BYO vision model or heuristics |

Curl / raw HTTP still work without either package ([BINDING](../../BINDING.md) §2).

## Install

Happy path (seat re-exports `ComputerEngine` / `navigateToUrl`; client still installs transitively):

```bash
npm install @useapron/seat
```

Or install both when you already wire the client yourself:

```bash
npm install @useapron/client @useapron/seat
```

From a sibling checkout (unpublished):

```bash
npm install ../apron/packages/client ../apron/packages/seat
```

## Quick use — `runSeatSession`

Builds the engine, leases, optionally navigates, runs the policy loop, then parks/recycles:

```ts
import {
  defaultSeatTiming,
  runSeatSession,
  type SeatDecideInput,
  type SeatDecision,
} from "@useapron/seat";

async function decide(input: SeatDecideInput): Promise<SeatDecision> {
  // Pass input.observation.imageBase64 (+ optional elements) to your model.
  // return { kind: "act", action: { type: "click", x: 100, y: 200 } };
  // return { kind: "utility", utility: { op: "run", tool: "kebab-case", argv: ["Hi"] } };
  // return { kind: "need_human", reason: "CAPTCHA" };
  void input;
  return { kind: "done", reason: "stub" };
}

const result = await runSeatSession({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
  agentId: "my-agent",
  goal: {
    text: "Open https://example.com and confirm the heading",
    allowedActions: ["click", "type", "key", "scroll"],
  },
  decide: { decide },
  timing: defaultSeatTiming({ exitRateMu: 0 }),
  startUrl: "https://example.com",
  record: true,
  recycle: true,
  maxIterations: 12,
  maxSameActionStreak: 3,
  maxSameScreenStreak: 6,
});

console.log(result.stoppedReason, result.steps.length, result.vncUrl);
```

Defaults: desktop `capture: "screenshot"`; `leaseKind: "phone"` → `capture: "observe"`. Override with `captureObservation` or `capture: "screenshot" | "observe"`.

### Workspaces (client ≥ 0.1.4 / gateway ≥ 0.5.0)

Pass `workspaceId` on the session/loop — seat leases with async attach, then **waits** until `workspace_status` is ready before navigate / `beforeLoop` / observe:

```ts
await runSeatSession({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
  goal: { text: "Continue from prior materials" },
  workspaceId: "ws-…",
  workspaceAutoExport: true,
  seatWorkMaxBytes: 64 * 1024 * 1024,
  decide: { decide },
  timing: defaultSeatTiming({ exitRateMu: 0 }),
  recycle: true,
});
```

CRUD / manual export-import stay on the re-exported `ComputerEngine` (`createWorkspace`, `execute({ type: "workspace_export", … })`, …). Types: `ComputerWorkspaceInfo`, `ComputerWorkspaceStatus`.

### Phone

```ts
await runSeatSession({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
  goal: { text: "Open Settings → About phone" },
  leaseKind: "phone",
  timing: defaultSeatTiming({ exitRateMu: 0 }),
  decide: { decide },
  maxSameActionStreak: 3,
  maxSameScreenStreak: 6,
});
```

### Advanced — injectable engine

Hosts that already hold a `ComputerEngine` (tests, custom lease, `reuseSession`) keep using `runSeatPolicyLoop`:

```ts
import { ComputerEngine } from "@useapron/seat"; // or @useapron/client
import {
  captureScreenshotObservation,
  defaultSeatTiming,
  runSeatPolicyLoop,
} from "@useapron/seat";

const engine = new ComputerEngine({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
});

const result = await runSeatPolicyLoop(engine, {
  goal: { text: "Find the pricing page" },
  timing: defaultSeatTiming({ exitRateMu: 0 }),
  maxIterations: 12,
  decide: { decide },
  captureObservation: ({ iteration }) =>
    captureScreenshotObservation(engine, iteration),
});
```

### Seat utilities

`decide` may return `{ kind: "utility", utility: { op, query?, tool?, argv?, args? } }`. The loop calls `engine.execute({ type: "utility", … })` (desktop Kimoyo; phone → 404). Optional `goal.allowedUtilityOps` or include `"utility"` in `allowedActions`. Utility steps do not run `settleAfterAction` and do not advance UI screen-streak state. Successful utility responses are stored on `SeatStepRecord.utilityData`.

### Rank + fill after search/describe (0.1.5+)

Host-side tool pick and schema-aware args via pluggable ports (inference stays outside the gateway):

```ts
import {
  createJevUtilityArgsFiller,
  createJevUtilityRanker,
  fillUtilityArgs,
  rankUtilityTools,
  utilityDescribeSchema,
  utilitySearchTools,
} from "@useapron/seat";

const tools = utilitySearchTools(searchStep.utilityData);
const ranked = await rankUtilityTools({
  goal: "Make this string kebab-case: Hello",
  tools,
  ranker: createJevUtilityRanker(), // or BYO UtilityToolRanker / createHeuristicUtilityRanker()
});
// … utility.describe(ranked.tool) …
const schema = utilityDescribeSchema(describeStep.utilityData)!;
const filled = await fillUtilityArgs({
  goal: "Make this string kebab-case: Hello",
  tool: ranked.tool,
  schema,
  filler: createJevUtilityArgsFiller(), // or BYO / createHeuristicUtilityArgsFiller()
});
if (filled.missing.length || filled.confidence < 0.45) {
  // need_human — do not run
}
// … utility.run({ tool: ranked.tool, args: filled.args })
```

**Tool pick needs a ranker** (Jev convenience or BYO). Apron does not embed a model.

| Factory | Use |
|---------|-----|
| `createJevUtilityRanker` / `createJevUtilityArgsFiller` | Default product path (`JEV_API_KEY`) |
| `createHeuristicUtilityRanker` / `createHeuristicUtilityArgsFiller` | Degraded / unit tests only |
| BYO `UtilityToolRanker` / `UtilityArgsFiller` | Any host LLM — implement the port (no second vendor SDK in seat) |

BYO stub (replace the body with your LLM call):

```ts
import type { UtilityArgsFiller, UtilityToolRanker } from "@useapron/seat";

const ranker: UtilityToolRanker = {
  name: "my-llm",
  async rank({ goal, tools }) {
    // e.g. ask your model to pick tools[i].name
    return { tool: tools[0]!.name, confidence: 0.5, rationale: `stub for: ${goal}` };
  },
};

const filler: UtilityArgsFiller = {
  name: "my-llm",
  async fill({ goal, tool, schema }) {
    // e.g. ask your model for JSON args matching schema.properties
    return {
      args: {},
      confidence: 0.4,
      missing: schema.required ?? [],
      rationale: `stub fill ${tool} for: ${goal}`,
    };
  },
};

await rankUtilityTools({ goal, tools, ranker });
await fillUtilityArgs({ goal, tool, schema, filler });
```

Live matrix: [`demos/utility-agent`](../../demos/utility-agent/) (`npm run stress` — Jev factories). Binding: [`BINDING.md`](../../BINDING.md) §7a.

## Develop

```bash
cd packages/seat
npm install
npm test
npm run build
```

## Release (CI)

Publishes from GitHub Actions on a version tag via **npm Trusted Publisher** (OIDC) — no long-lived `NPM_TOKEN`. Not on every `main` push.

### One-time npm setup

On [npm package settings](https://www.npmjs.com/package/@useapron/seat) → **Trusted Publisher** → GitHub Actions (create the empty scoped package under `useapron` first if needed):

| Field | Value |
|-------|--------|
| Organization or user | `Rouche01` |
| Repository | `apron` |
| Workflow filename | `publish-seat.yml` (filename only) |

Allow direct `npm publish` if the UI offers staged-only vs publish.

### Each release

1. Bump `"version"` in `package.json` (currently `0.1.6`)
2. Merge to the default branch
3. Tag and push (must match the version):

```bash
git tag seat-v0.1.6
git push origin seat-v0.1.6
```

Push the tag **once**. Re-running the workflow or re-pushing the same tag will no-op if that version is already on npm (workflow skips). Do not force-recreate `seat-v*` tags after a successful publish.

Workflow: [`.github/workflows/publish-seat.yml`](../../.github/workflows/publish-seat.yml).

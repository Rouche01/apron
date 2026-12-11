import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  rankUtilityTools,
  utilitySearchTools,
} from "../src/rank-utility.js";

describe("utilitySearchTools", () => {
  it("parses result.tools objects", () => {
    const tools = utilitySearchTools({
      ok: true,
      op: "search",
      result: {
        tools: [
          { name: "kebab-case", summary: "Convert to kebab" },
          { name: "pdf-merge", aliases: ["merge-pdf"] },
        ],
      },
    });
    assert.equal(tools.length, 2);
    assert.equal(tools[0]?.name, "kebab-case");
    assert.equal(tools[0]?.summary, "Convert to kebab");
    assert.deepEqual(tools[1]?.aliases, ["merge-pdf"]);
  });

  it("accepts top-level tools and string entries", () => {
    const tools = utilitySearchTools({
      tools: ["image-resize", { id: "hash-file" }],
    });
    assert.deepEqual(
      tools.map((t) => t.name),
      ["image-resize", "hash-file"]
    );
  });

  it("returns [] for missing/invalid payloads", () => {
    assert.deepEqual(utilitySearchTools(null), []);
    assert.deepEqual(utilitySearchTools({ result: {} }), []);
  });
});

describe("rankUtilityTools heuristic", () => {
  const catalog = [
    { name: "pdf-merge", summary: "Merge PDF files" },
    { name: "kebab-case", summary: "Convert string to kebab-case", aliases: ["slugify"] },
    { name: "image-resize", summary: "Resize a PNG or JPEG image" },
  ];

  it("picks kebab-case for a case-convert goal", async () => {
    const ranked = await rankUtilityTools({
      goal: "Make this string kebab-case: Hello Apron Utility",
      tools: catalog,
      backend: "heuristic",
    });
    assert.equal(ranked.tool, "kebab-case");
    assert.equal(ranked.backend, "heuristic");
    assert.ok(ranked.confidence >= 0.5);
  });

  it("picks image-resize for a resize goal", async () => {
    const ranked = await rankUtilityTools({
      goal: "Resize seeded.png to width 32 as resized.png",
      tools: catalog,
    });
    assert.equal(ranked.tool, "image-resize");
    assert.ok(ranked.confidence >= 0.5);
  });

  it("preserves search order on ties / weak signal", async () => {
    const ranked = await rankUtilityTools({
      goal: "do the thing",
      tools: [
        { name: "alpha-tool" },
        { name: "beta-tool" },
      ],
    });
    assert.equal(ranked.tool, "alpha-tool");
    assert.ok(ranked.confidence < 0.5);
  });

  it("rejects empty tools", async () => {
    await assert.rejects(
      () => rankUtilityTools({ goal: "x", tools: [] }),
      /empty/
    );
  });

  it("rejects jev until implemented", async () => {
    await assert.rejects(
      () =>
        rankUtilityTools({
          goal: "kebab",
          tools: catalog,
          backend: "jev",
        }),
      /jev/
    );
  });
});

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

  it("picks Kimoyo `case` when kebab-case is only an alias", async () => {
    // Live search for "kebab-case": name=case, aliases include kebab-case
    const ranked = await rankUtilityTools({
      goal: "Make this string kebab-case: Hello Apron Utility",
      tools: [
        {
          name: "case",
          summary:
            "Convert text between camelCase, snake_case, kebab-case, Title Case",
          aliases: ["kebab-case", "camel-case", "case-converter"],
        },
        { name: "batch-rename", summary: "Rename files with case changes" },
        { name: "sql-format", summary: "Pretty-print SQL keyword case" },
      ],
    });
    assert.equal(ranked.tool, "case");
    assert.ok(ranked.confidence >= 0.5);
  });

  it("prefers a real kebab-case tool over bare case without alias", async () => {
    const ranked = await rankUtilityTools({
      goal: "Make this string kebab-case: Hello Apron Utility",
      tools: [
        { name: "case", summary: "Case conversion helpers" },
        { name: "kebab-case", summary: "Convert string to kebab-case" },
        { name: "pdf-merge" },
      ],
    });
    assert.equal(ranked.tool, "kebab-case");
    assert.ok(ranked.confidence >= 0.5);
  });

  it("low confidence when only a compound fragment matches (no alias)", async () => {
    const ranked = await rankUtilityTools({
      goal: "Make this string kebab-case: Hello Apron Utility",
      tools: [{ name: "case", summary: "Case conversion helpers" }],
    });
    assert.equal(ranked.tool, "case");
    assert.ok(ranked.confidence < 0.45);
  });

  it("picks image-resize for a resize goal", async () => {
    const ranked = await rankUtilityTools({
      goal: "Resize seeded.png to width 32 as resized.png",
      tools: catalog,
    });
    assert.equal(ranked.tool, "image-resize");
    assert.ok(ranked.confidence >= 0.5);
  });

  it("prefers image-resize over video-resize for a .png goal", async () => {
    const ranked = await rankUtilityTools({
      goal: "Resize seeded.png to width 32 as resized.png",
      tools: [
        {
          name: "video-resize",
          summary:
            "Scale a video to a new width, height or percentage and re-encode it",
        },
        {
          name: "image-resize",
          summary:
            "Resize images by width, height or percentage with high-quality resampling",
        },
        {
          name: "pdf-resize",
          summary: "Change the paper size scaling content to fit",
        },
      ],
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

  it("jev without key fails closed", async () => {
    const prev = process.env.JEV_API_KEY;
    delete process.env.JEV_API_KEY;
    try {
      await assert.rejects(
        () =>
          rankUtilityTools({
            goal: "kebab",
            tools: catalog,
            backend: "jev",
          }),
        /JEV_API_KEY/
      );
    } finally {
      if (prev !== undefined) process.env.JEV_API_KEY = prev;
    }
  });
});


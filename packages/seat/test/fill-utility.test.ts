import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  createHeuristicUtilityArgsFiller,
  createJevUtilityArgsFiller,
  fillUtilityArgs,
  utilityDescribeSchema,
} from "../src/fill-utility.js";

const CASE_SCHEMA = {
  type: "object",
  properties: {
    text: { type: "string" },
    to: {
      type: "string",
      enum: ["camel", "snake", "kebab", "title", "lower", "upper"],
    },
    output: { type: "string" },
    overwrite: { type: "boolean", default: false },
  },
  required: ["to"],
};

const RESIZE_SCHEMA = {
  type: "object",
  properties: {
    input: { type: "string" },
    width: { type: "number" },
    height: { type: "number" },
    output: { type: "string" },
    overwrite: { type: "boolean" },
  },
  required: ["input"],
};

describe("utilityDescribeSchema", () => {
  it("reads result.input_schema", () => {
    const schema = utilityDescribeSchema({
      ok: true,
      op: "describe",
      result: { name: "case", input_schema: CASE_SCHEMA },
    });
    assert.deepEqual(schema?.required, ["to"]);
    assert.ok(schema?.properties?.to);
  });
});

describe("fillUtilityArgs heuristic", () => {
  const filler = createHeuristicUtilityArgsFiller();

  it("fills case tool text + to=kebab from goal", async () => {
    const filled = await fillUtilityArgs({
      goal: "Make this string kebab-case: Hello Apron Utility",
      tool: "case",
      schema: CASE_SCHEMA,
      filler,
    });
    assert.equal(filled.args.to, "kebab");
    assert.equal(filled.args.text, "Hello Apron Utility");
    assert.deepEqual(filled.missing, []);
    assert.equal(filled.backend, "heuristic");
    assert.ok(filled.confidence >= 0.5);
  });

  it("reports missing when to cannot be inferred", async () => {
    const filled = await fillUtilityArgs({
      goal: "Convert this somehow: Hello",
      tool: "case",
      schema: CASE_SCHEMA,
      filler,
    });
    assert.equal(filled.args.text, "Hello");
    assert.deepEqual(filled.missing, ["to"]);
    assert.ok(filled.confidence < 0.5);
  });

  it("fills image-resize input/width/output", async () => {
    const filled = await fillUtilityArgs({
      goal: "Resize seeded.png to width 32 as resized.png",
      tool: "image-resize",
      schema: RESIZE_SCHEMA,
      filler,
    });
    assert.equal(filled.args.input, "seeded.png");
    assert.equal(filled.args.width, 32);
    assert.equal(filled.args.output, "resized.png");
    assert.equal(filled.args.overwrite, true);
    assert.deepEqual(filled.missing, []);
  });

  it("jev factory without key fails closed", async () => {
    const prev = process.env.JEV_API_KEY;
    delete process.env.JEV_API_KEY;
    try {
      await assert.rejects(
        () =>
          fillUtilityArgs({
            goal: "x",
            tool: "case",
            schema: CASE_SCHEMA,
            filler: createJevUtilityArgsFiller(),
          }),
        /JEV_API_KEY/
      );
    } finally {
      if (prev !== undefined) process.env.JEV_API_KEY = prev;
    }
  });

  it("accepts BYO filler", async () => {
    const filled = await fillUtilityArgs({
      goal: "x",
      tool: "case",
      schema: CASE_SCHEMA,
      filler: {
        name: "byo",
        async fill() {
          return {
            args: { to: "kebab", text: "hi" },
            confidence: 0.95,
            missing: [],
            rationale: "forced",
          };
        },
      },
    });
    assert.equal(filled.backend, "byo");
    assert.equal(filled.args.to, "kebab");
  });
});

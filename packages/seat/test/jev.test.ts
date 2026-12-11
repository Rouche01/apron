import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  createJevUtilityArgsFiller,
  fillUtilityArgs,
} from "../src/fill-utility.js";
import { jevDecide } from "../src/jev.js";
import {
  createJevUtilityRanker,
  rankUtilityTools,
} from "../src/rank-utility.js";

function mockJevFetch(
  answers: Record<
    string,
    { type: "choice"; choice: string; confidence: number }
  >
): typeof fetch {
  return async (_input, init) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as {
      questions?: Record<string, unknown>;
    };
    assert.ok(body.questions);
    return new Response(
      JSON.stringify({ model: "jev-test", answers }),
      { status: 200, headers: { "Content-Type": "application/json" } }
    );
  };
}

describe("jevDecide", () => {
  it("posts choice questions and maps answers", async () => {
    const result = await jevDecide({
      apiKey: "test-key",
      fetchImpl: mockJevFetch({
        tool: { type: "choice", choice: "case", confidence: 0.91 },
      }),
      state: { goal: "kebab" },
      questions: {
        tool: {
          type: "choice",
          instructions: "pick",
          criteria: { case: "case tool", "pdf-merge": null },
        },
      },
    });
    assert.equal(result.answers.tool?.choice, "case");
    assert.equal(result.answers.tool?.confidence, 0.91);
    assert.match(result.rationale, /jev/);
  });

  it("requires api key", async () => {
    const prev = process.env.JEV_API_KEY;
    delete process.env.JEV_API_KEY;
    try {
      await assert.rejects(
        () =>
          jevDecide({
            state: {},
            questions: {
              q: { type: "choice", instructions: "x", criteria: { a: null } },
            },
          }),
        /JEV_API_KEY/
      );
    } finally {
      if (prev !== undefined) process.env.JEV_API_KEY = prev;
    }
  });
});

describe("rankUtilityTools jev", () => {
  it("selects tool from mocked Jev choice", async () => {
    const ranked = await rankUtilityTools({
      goal: "Make this string kebab-case: Hello",
      tools: [
        { name: "case", summary: "case convert", aliases: ["kebab-case"] },
        { name: "pdf-merge" },
      ],
      ranker: createJevUtilityRanker({
        apiKey: "test-key",
        fetchImpl: mockJevFetch({
          tool: { type: "choice", choice: "case", confidence: 0.88 },
        }),
      }),
    });
    assert.equal(ranked.tool, "case");
    assert.equal(ranked.backend, "jev");
    assert.equal(ranked.confidence, 0.88);
  });
});

describe("fillUtilityArgs jev", () => {
  it("fills case args from mocked per-field choices", async () => {
    const filled = await fillUtilityArgs({
      goal: "Make this string kebab-case: Hello Apron",
      tool: "case",
      schema: {
        type: "object",
        required: ["to"],
        properties: {
          text: { type: "string" },
          to: {
            type: "string",
            enum: ["kebab", "snake", "camel"],
          },
        },
      },
      filler: createJevUtilityArgsFiller({
        apiKey: "test-key",
        fetchImpl: async (_input, init) => {
          const body = JSON.parse(String(init?.body ?? "{}")) as {
            questions: Record<
              string,
              { criteria: Record<string, string | null> }
            >;
          };
          const answers: Record<
            string,
            { type: "choice"; choice: string; confidence: number }
          > = {};
          for (const [qid, q] of Object.entries(body.questions)) {
            if (qid === "arg_to") {
              answers[qid] = {
                type: "choice",
                choice: "kebab",
                confidence: 0.9,
              };
            } else if (qid === "arg_text") {
              const textId = Object.keys(q.criteria).find((k) =>
                (q.criteria[k] ?? "").includes("Hello")
              );
              assert.ok(textId);
              answers[qid] = {
                type: "choice",
                choice: textId!,
                confidence: 0.85,
              };
            }
          }
          return new Response(JSON.stringify({ model: "jev-test", answers }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        },
      }),
    });
    assert.equal(filled.backend, "jev");
    assert.equal(filled.args.to, "kebab");
    assert.equal(filled.args.text, "Hello Apron");
    assert.deepEqual(filled.missing, []);
  });
});

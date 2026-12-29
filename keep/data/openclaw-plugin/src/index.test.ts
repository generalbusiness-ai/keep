/** Production helpers and registered plugin behavior. Run with npm test. */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import register, {
  INGEST_ROLES, detectInflection, estimateTokens, extractText,
  formatTurn, sessionItemId, sessionTags, truncate,
} from "./index.js";
import { buildKeepMcpLaunch, KeepMcpTransport, timeoutForState } from "./mcp-transport.js";

describe("extractText", () => {
  it("returns string content as-is", () => {
    assert.equal(extractText("hello"), "hello");
  });

  it("extracts text from content blocks", () => {
    const blocks = [
      { type: "text", text: "first" },
      { type: "image", url: "http://example.com/img.png" },
      { type: "text", text: "second" },
    ];
    assert.equal(extractText(blocks), "first\nsecond");
  });

  it("skips non-text blocks", () => {
    const blocks = [{ type: "image", url: "..." }];
    assert.equal(extractText(blocks), "");
  });

  it("handles empty array", () => {
    assert.equal(extractText([]), "");
  });

  it("JSON-stringifies objects", () => {
    const obj = { key: "value" };
    assert.equal(extractText(obj), '{"key":"value"}');
  });

  it("returns empty for null/undefined", () => {
    assert.equal(extractText(null), "");
    assert.equal(extractText(undefined), "");
  });
});

describe("truncate", () => {
  it("returns short text unchanged", () => {
    assert.equal(truncate("hi", 10), "hi");
  });

  it("truncates long text with ellipsis", () => {
    assert.equal(truncate("hello world", 5), "hello…");
  });

  it("handles exact limit", () => {
    assert.equal(truncate("exact", 5), "exact");
  });
});

describe("estimateTokens", () => {
  it("estimates ~4 chars per token", () => {
    assert.equal(estimateTokens("hello world!"), 3);
  });

  it("returns 0 for empty string", () => {
    assert.equal(estimateTokens(""), 0);
  });

  it("rounds up", () => {
    assert.equal(estimateTokens("hi"), 1);
  });
});

describe("buildKeepMcpLaunch", () => {
  it("passes the store path explicitly when KEEP_STORE_PATH is set", () => {
    const launch = buildKeepMcpLaunch("keep", {
      KEEP_STORE_PATH: "/tmp/hermes-keep",
      KEEP_EMBED_PROBE: "1",
      OLLAMA_HOST: "http://127.0.0.1:11434",
      UNRELATED_SECRET: "ignore-me",
    });

    assert.equal(launch.command, "keep");
    assert.deepEqual(launch.args, ["--store", "/tmp/hermes-keep", "mcp"]);
    assert.equal(launch.env?.KEEP_STORE_PATH, "/tmp/hermes-keep");
    assert.equal(launch.env?.KEEP_EMBED_PROBE, "1");
    assert.equal(launch.env?.OLLAMA_HOST, "http://127.0.0.1:11434");
    assert.equal(launch.env?.UNRELATED_SECRET, undefined);
  });

  it("uses the default mcp args when no explicit store is configured", () => {
    const launch = buildKeepMcpLaunch("keep", {
      OPENAI_API_KEY: "test-key",
    });

    assert.deepEqual(launch.args, ["mcp"]);
    assert.equal(launch.env?.OPENAI_API_KEY, "test-key");
  });
});

describe("sessionItemId", () => {
  it("prefers sessionKey over sessionId", () => {
    assert.equal(
      sessionItemId({ sessionKey: "agent:main:webchat:direct:gw", sessionId: "uuid-123" }),
      "agent:main:webchat:direct:gw",
    );
  });

  it("falls back to sessionId when sessionKey is absent", () => {
    assert.equal(
      sessionItemId({ sessionId: "uuid-123" }),
      "uuid-123",
    );
  });

  it("falls back to sessionId when sessionKey is empty", () => {
    assert.equal(
      sessionItemId({ sessionKey: "", sessionId: "uuid-123" }),
      "uuid-123",
    );
  });
});

describe("sessionTags", () => {
  it("includes both session_key and session_id when key is present", () => {
    const tags = sessionTags({
      sessionKey: "agent:main:tg:direct:12345",
      sessionId: "uuid-abc",
    });
    assert.equal(tags.session_key, "agent:main:tg:direct:12345");
    assert.equal(tags.session_id, "uuid-abc");
  });

  it("omits session_key when absent", () => {
    const tags = sessionTags({ sessionId: "uuid-abc" });
    assert.equal(tags.session_key, undefined);
    assert.equal(tags.session_id, "uuid-abc");
  });

  it("merges extra tags", () => {
    const tags = sessionTags({
      sessionKey: "agent:main:webchat:direct:gw",
      sessionId: "uuid-abc",
      extra: { role: "user", type: "compaction-summary" },
    });
    assert.equal(tags.role, "user");
    assert.equal(tags.type, "compaction-summary");
    assert.equal(tags.session_key, "agent:main:webchat:direct:gw");
  });
});

describe("formatTurn", () => {
  it("formats user and assistant messages into a turn block", () => {
    const msgs = [
      { role: "user", content: "What's the plan?" },
      { role: "assistant", content: "Here's what I think..." },
    ];
    const result = formatTurn(msgs, 2000);
    assert.ok(result.includes("[user] What's the plan?"));
    assert.ok(result.includes("[assistant] Here's what I think..."));
    // Separated by double newline
    assert.ok(result.includes("\n\n"));
  });

  it("skips system and tool messages", () => {
    const msgs = [
      { role: "system", content: "You are helpful" },
      { role: "user", content: "hello" },
      { role: "tool", content: '{"result": 42}' },
      { role: "assistant", content: "hi" },
    ];
    const result = formatTurn(msgs, 2000);
    assert.ok(!result.includes("[system]"));
    assert.ok(!result.includes("[tool]"));
    assert.ok(result.includes("[user] hello"));
    assert.ok(result.includes("[assistant] hi"));
  });

  it("truncates user messages at maxInlineLength", () => {
    const longContent = "x".repeat(600);
    const msgs = [{ role: "user", content: longContent }];
    const result = formatTurn(msgs, 200);
    // [user] prefix + 200 chars + ellipsis
    assert.ok(result.length < 220);
    assert.ok(result.endsWith("…"));
  });

  it("truncates assistant messages at maxInlineLength", () => {
    const longContent = "y".repeat(300);
    const msgs = [{ role: "assistant", content: longContent }];
    const result = formatTurn(msgs, 100);
    // Should truncate at 100
    assert.ok(result.includes("…"));
    assert.ok(result.length < 120);
  });

  it("returns empty for no ingestable messages", () => {
    const msgs = [
      { role: "system", content: "You are helpful" },
      { role: "tool", content: "result" },
    ];
    assert.equal(formatTurn(msgs, 2000), "");
  });

  it("skips messages with empty content", () => {
    const msgs = [
      { role: "user", content: "" },
      { role: "assistant", content: "response" },
    ];
    const result = formatTurn(msgs, 2000);
    assert.ok(!result.includes("[user]"));
    assert.ok(result.includes("[assistant] response"));
  });
});

describe("detectInflection", () => {
  it("detects explicit transition", () => {
    const msgs = [{ role: "user", content: "ok, let's move on to testing" }];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, true);
    assert.equal(result.reason, "explicit-transition");
  });

  it("detects commitment language", () => {
    const msgs = [{ role: "user", content: "go ahead and ship it" }];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, true);
    assert.equal(result.reason, "commitment");
  });

  it("detects substantial assistant response", () => {
    const msgs = [
      { role: "assistant", content: "x".repeat(2001) },
    ];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, true);
    assert.equal(result.reason, "substantial-response");
  });

  it("returns false for normal conversation", () => {
    const msgs = [
      { role: "user", content: "what's the status?" },
      { role: "assistant", content: "Everything looks good." },
    ];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, false);
  });

  it("ignores assistant content for transition markers", () => {
    const msgs = [
      { role: "assistant", content: "let's move on to the next thing" },
    ];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, false);
  });

  it("handles content blocks", () => {
    const msgs = [
      {
        role: "user",
        content: [{ type: "text", text: "let's wrap up for tonight" }],
      },
    ];
    const result = detectInflection(msgs);
    assert.equal(result.shouldReflect, true);
    assert.equal(result.reason, "explicit-transition");
  });
});

describe("timeoutForState", () => {
  it("returns fast timeout for assemble", () => {
    assert.equal(timeoutForState("get"), 8_000);
  });

  it("returns write timeout for mutations", () => {
    assert.equal(timeoutForState("put"), 15_000);
    assert.equal(timeoutForState("move"), 15_000);
    assert.equal(timeoutForState("tag"), 15_000);
  });

  it("returns long timeout for queries and compact", () => {
    assert.equal(timeoutForState("query-resolve"), 30_000);
    assert.equal(timeoutForState("openclaw-compact"), 30_000);
  });

  it("returns default for unknown states", () => {
    assert.equal(timeoutForState("custom-flow"), 10_000);
    assert.equal(timeoutForState(undefined), 10_000);
  });
});

const message = { role: "user", content: "test note" };
const text = (value: string) => [{ type: "text", text: value }];
const done = (data: unknown) => ({ structuredContent: { status: "done", ticks: 1, data } });

function plugin(reply: (...args: any[]) => any) {
  let create: () => any;
  const globals = globalThis as any;
  const symbol = Symbol.for("keep.mcpTransportState");
  delete globals[symbol];
  register({
    registerContextEngine(_name: string, factory: () => any) { create = factory; },
    registerTool() {},
    registerCli() {},
    on() {},
  });
  const mcp = globals[symbol].mcp;
  mcp.client = { callTool: async (...args: any[]) => reply(...args) };
  return { engine: create!(), mcp };
}

describe("context engine writes", () => {
  it("counts only user and assistant messages after a confirmed put", async () => {
    const calls: any[] = [];
    const { engine } = plugin(request => {
      calls.push(request);
      return done({ stored: { id: "sample" } });
    });
    assert.deepEqual(await engine.ingest({ sessionId: "sample", message }), { ingested: true });
    const messages = [message, { role: "assistant", content: "ok" }, { role: "tool", content: "skip" }];
    assert.deepEqual(await engine.ingestBatch({ sessionId: "sample", messages }), { ingestedCount: 2 });
    assert.equal(calls.length, 2);
    assert.equal(calls[1].arguments.state, "put");
    assert.equal(calls[1].arguments.params.id, "sample");
    assert.equal(calls[1].arguments.params.content, "[user] test note\n\n[assistant] ok");
  });

  for (const [name, result] of Object.entries({
    "tool error": { ...done({ stored: { id: "sample" } }), isError: true, content: text("failed") },
    "flow error": { structuredContent: { status: "error", data: { error: "failed" } } },
    "failed binding": done({ stored: { error: "invalid note" } }),
    "missing stored ID": done({ stored: {} }),
    "missing binding": done({}),
    "stopped flow": { structuredContent: { status: "stopped", cursor: "resume" } },
    "unstructured message": { content: text("success") },
  })) {
    it(`does not report ingestion for ${name}`, async () => {
      const { engine } = plugin(() => result);
      assert.deepEqual(await engine.ingest({ sessionId: "sample", message }), { ingested: false });
      assert.deepEqual(await engine.ingestBatch({ sessionId: "sample", messages: [message] }), { ingestedCount: 0 });
    });
  }

  it("links a subagent to its parent and leaves its note after completion", async () => {
    const calls: any[] = [];
    const { engine } = plugin(request => {
      calls.push(request.arguments);
      return done({ stored: { id: "child" } });
    });
    const prep = await engine.prepareSubagentSpawn({ childSessionKey: "child", parentSessionKey: "parent" });
    assert.equal(typeof prep.rollback, "function");
    await engine.onSubagentEnded({ childSessionKey: "child", reason: "completed" });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].params.id, "child");
    assert.equal(calls[0].params.tags.parent_session, "parent");
  });
});

describe("transport", () => {
  it("preserves the status, cursor and rendering of a stopped flow", async () => {
    const paused = { status: "stopped", ticks: 2, cursor: "resume", rendered: "Paused" };
    const { mcp } = plugin(() => ({ structuredContent: paused, content: text("Paused") }));
    assert.deepEqual(await mcp.flow({ state: "get", token_budget: 64 }), paused);
  });

  it("keeps prompt text and accepts legacy JSON flow responses", async () => {
    const { mcp } = plugin(({ name }) => name === "keep_prompt"
      ? { content: text("Prompt"), structuredContent: { status: "done" } }
      : { content: text(JSON.stringify({ status: "done", data: { stored: { id: "a" } } })) });
    assert.equal(await mcp.prompt({ name: "reflect" }), "Prompt");
    await mcp.put({ id: "a", content: "test" });
  });

  it("passes the memory search timeout through to the SDK", async () => {
    let timeout;
    const { mcp } = plugin((_request, _schema, opts) => {
      timeout = opts.timeout;
      return done({});
    });
    await mcp.flow({ state: "memory-search" });
    assert.equal(timeout, 15000);
  });

  it("does not retry a put after losing its response", async () => {
    const mcp = new KeepMcpTransport() as any;
    let attempts = 0;
    mcp.connect = async () => {
      mcp.client = { async callTool() {
        attempts++;
        mcp.client = null;
        throw new Error("response lost");
      }};
    };
    await assert.rejects(mcp.put({ content: "sample" }), /response lost/);
    assert.equal(attempts, 1);
  });
});

describe("INGEST_ROLES", () => {
  it("includes user and assistant", () => {
    assert.ok(INGEST_ROLES.has("user"));
    assert.ok(INGEST_ROLES.has("assistant"));
  });

  it("excludes system, tool, toolResult", () => {
    assert.ok(!INGEST_ROLES.has("system"));
    assert.ok(!INGEST_ROLES.has("tool"));
    assert.ok(!INGEST_ROLES.has("toolResult"));
    assert.ok(!INGEST_ROLES.has("tool_result"));
  });
});

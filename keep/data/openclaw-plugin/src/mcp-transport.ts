/**
 * MCP transport layer for keep.
 *
 * Manages a persistent `keep mcp` stdio process. All keep operations
 * go through MCP tool calls (keep_flow, keep_prompt, keep_help).
 *
 * Lifecycle:
 *   connect()    → spawn process, initialize client
 *   callTool()   → invoke an MCP tool (with timeout)
 *   disconnect() → close transport, terminate process
 *
 * Reconnects on the next request after a transport error.
 * All calls have timeouts to prevent hung agent turns.
 */

import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

// ---------------------------------------------------------------------------
// Timeouts (milliseconds)
// ---------------------------------------------------------------------------

/** Max time to spawn and connect to keep mcp. */
const CONNECT_TIMEOUT_MS = 15_000;

/** Default per-call timeout for MCP tool invocations. */
const DEFAULT_CALL_TIMEOUT_MS = 10_000;

/** Timeout for calls that may trigger background work (put, move). */
const WRITE_CALL_TIMEOUT_MS = 15_000;

/** Timeout for assemble — on the hot path, must be fast. */
const ASSEMBLE_TIMEOUT_MS = 8_000;

/** Timeout for longer operations (reflect prompts, compact). */
const LONG_CALL_TIMEOUT_MS = 30_000;

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type KeepLogger = {
  debug?: (message: string) => void;
  info: (message: string) => void;
  warn: (message: string) => void;
  error: (message: string) => void;
};

export type KeepFlowParams = {
  state?: string;
  params?: Record<string, unknown>;
  budget?: number;
  token_budget?: number;
  cursor?: string;
  state_doc_yaml?: string;
};

export type KeepFlowResult = {
  status: "done" | "error" | "stopped";
  ticks: number;
  data?: Record<string, unknown>;
  cursor?: string;
  rendered?: string;
  tried_queries?: string[];
};

export type KeepPromptParams = {
  name?: string;
  text?: string;
  id?: string;
  tags?: Record<string, string>;
  since?: string;
  scope?: string;
  token_budget?: number;
};

export type KeepMcpLaunch = {
  command: string;
  args: string[];
  env?: Record<string, string>;
};

const FORWARDED_ENV_KEYS = new Set([
  "ANTHROPIC_API_KEY",
  "CLAUDE_CODE_OAUTH_TOKEN",
  "GEMINI_API_KEY",
  "GOOGLE_API_KEY",
  "GOOGLE_CLOUD_LOCATION",
  "GOOGLE_CLOUD_PROJECT",
  "HERMES_HOME",
  "KEEP_CONFIG",
  "KEEP_EMBED_PROBE",
  "KEEP_LOCAL_ONLY",
  "KEEP_STORE_PATH",
  "KEEP_TRACE",
  "KEEP_VERBOSE",
  "KEEPNOTES_API_KEY",
  "KEEPNOTES_API_URL",
  "KEEPNOTES_PROJECT",
  "MISTRAL_API_KEY",
  "OLLAMA_HOST",
  "OPENAI_API_KEY",
  "OPENROUTER_API_KEY",
  "VOYAGE_API_KEY",
]);

// ---------------------------------------------------------------------------
// Timeout helper
// ---------------------------------------------------------------------------

function withTimeout<T>(promise: Promise<T>, ms: number, label: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(`[keep-mcp] ${label} timed out after ${ms}ms`));
    }, ms);

    promise.then(
      (val) => { clearTimeout(timer); resolve(val); },
      (err) => { clearTimeout(timer); reject(err); },
    );
  });
}

export function buildKeepMcpLaunch(
  keepCommand: string,
  baseEnv: NodeJS.ProcessEnv = process.env,
): KeepMcpLaunch {
  const env: Record<string, string> = {};
  for (const [key, value] of Object.entries(baseEnv)) {
    if (typeof value !== "string" || value.trim() === "") continue;
    if (key.startsWith("KEEP_") || FORWARDED_ENV_KEYS.has(key)) {
      env[key] = value;
    }
  }

  const args = ["mcp"];
  const storePath = (baseEnv.KEEP_STORE_PATH || "").trim();
  if (storePath) {
    // Pass the store explicitly because many MCP hosts only inherit a
    // minimal safe environment into stdio children.
    args.unshift(storePath);
    args.unshift("--store");
  }

  return { command: keepCommand, args, env };
}

// ---------------------------------------------------------------------------
// Transport
// ---------------------------------------------------------------------------

export class KeepMcpTransport {
  private client: Client | null = null;
  private transport: StdioClientTransport | null = null;
  private connecting: Promise<void> | null = null;
  private logger: KeepLogger;
  private keepCommand: string;

  constructor(opts?: { logger?: KeepLogger; keepCommand?: string }) {
    this.logger = opts?.logger ?? {
      info: (m) => console.log(`[keep-mcp] ${m}`),
      warn: (m) => console.warn(`[keep-mcp] ${m}`),
      error: (m) => console.error(`[keep-mcp] ${m}`),
    };
    this.keepCommand = opts?.keepCommand ?? "keep";
  }

  /** Spawn `keep mcp` and connect the MCP client. */
  async connect(): Promise<void> {
    if (this.connecting) return this.connecting;
    if (this.client) return;
    this.connecting = this._connect();
    try {
      await this.connecting;
    } finally {
      this.connecting = null;
    }
  }

  private async _connect(): Promise<void> {
    const launch = buildKeepMcpLaunch(this.keepCommand);
    this.logger.info(
      launch.args[0] === "--store"
        ? `Spawning keep mcp process (store=${launch.args[1]})`
        : "Spawning keep mcp process",
    );

    this.transport = new StdioClientTransport(launch);

    const client = new Client(
      { name: "keep-openclaw-plugin", version: "0.165.0" },
      { capabilities: {} },
    );

    // Handle transport close — mark as disconnected for reconnect
    const thisTransport = this.transport;
    this.transport.onclose = () => {
      this.logger.warn("keep mcp process exited");
      // Only clear references if this is still the active transport.
      // A new _connect() may have already replaced it.
      if (this.transport === thisTransport) {
        this.client = null;
        this.transport = null;
      }
    };

    this.transport.onerror = (err) => {
      this.logger.error(`keep mcp transport error: ${err}`);
    };

    // Publish the client only after the handshake. Concurrent callers share
    // the same connection attempt and never use a half-connected SDK client.
    try {
      await withTimeout(client.connect(thisTransport), CONNECT_TIMEOUT_MS, "connect");
      if (this.transport !== thisTransport) throw new Error("keep mcp disconnected");
      this.client = client;
      this.logger.info(`Connected to keep mcp (pid=${thisTransport.pid})`);
    } catch (error) {
      if (this.transport === thisTransport) await this.disconnect();
      throw error;
    }
  }

  /** Ensure connected, reconnecting if needed. */
  private async ensureConnected(): Promise<Client> {
    if (!this.client) {
      await this.connect();
    }
    if (!this.client) {
      throw new Error("Failed to connect to keep mcp");
    }
    return this.client;
  }

  /** Connect before dispatch. Never repeat a write after losing its reply. */
  async callTool(
    name: string,
    args: Record<string, unknown>,
    timeoutMs: number = DEFAULT_CALL_TIMEOUT_MS,
  ): Promise<unknown> {
    const client = await this.ensureConnected();
    const result = await client.callTool(
      { name, arguments: args },
      undefined,
      { timeout: timeoutMs },
    );
    const text = Array.isArray(result.content)
      ? result.content
          .filter((block: any) => block.type === "text" && typeof block.text === "string")
          .map((block: any) => block.text)
          .join("\n")
      : "";
    if (result.isError) throw new Error(text || `${name} failed`);
    // Flow text can be a human-readable rendering of a stopped flow.
    // The structured result carries its status, bindings and resume cursor.
    if (name === "keep_prompt" && text) return text;
    if (result.structuredContent != null) return result.structuredContent;
    if (text) {
      try { return JSON.parse(text); } catch { return text; }
    }
    return result;
  }

  /** Run a keep flow via MCP. Uses appropriate timeout per state doc. */
  async flow(params: KeepFlowParams): Promise<KeepFlowResult> {
    const args: Record<string, unknown> = {};
    if (params.state) args.state = params.state;
    if (params.params) args.params = params.params;
    if (params.budget) args.budget = params.budget;
    if (params.token_budget) args.token_budget = params.token_budget;
    if (params.cursor) args.cursor = params.cursor;
    if (params.state_doc_yaml) args.state_doc_yaml = params.state_doc_yaml;

    // Pick timeout based on operation type
    const timeout = timeoutForState(params.state);

    const result = await this.callTool("keep_flow", args, timeout) as KeepFlowResult;
    if (result?.status === "error" || result?.data?.error) {
      throw new Error(String(result.data?.error || "keep flow failed"));
    }
    if (result?.status !== "done" && result?.status !== "stopped") {
      throw new Error("Invalid keep flow response");
    }
    return result;
  }

  /** A completed sequence can still contain a failed or missing put action. */
  async put(params: Record<string, unknown>): Promise<void> {
    const result = await this.flow({ state: "put", params });
    const stored = result.data?.stored as { id?: string; error?: unknown } | undefined;
    if (result.status !== "done" || stored?.error || typeof stored?.id !== "string" || !stored.id.trim()) {
      throw new Error(String(stored?.error || "Keep did not confirm storing the note"));
    }
  }

  /** Render a keep prompt via MCP. */
  async prompt(params: KeepPromptParams): Promise<string> {
    const args: Record<string, unknown> = {};
    if (params.name) args.name = params.name;
    if (params.text) args.text = params.text;
    if (params.id) args.id = params.id;
    if (params.tags) args.tags = params.tags;
    if (params.since) args.since = params.since;
    if (params.scope) args.scope = params.scope;
    if (params.token_budget != null) args.token_budget = params.token_budget;

    // Assemble prompts are on the hot path — use assemble timeout
    const timeout = params.name === "openclaw-assemble"
      ? ASSEMBLE_TIMEOUT_MS
      : LONG_CALL_TIMEOUT_MS;

    const result = await this.callTool("keep_prompt", args, timeout);
    return typeof result === "string" ? result : JSON.stringify(result);
  }

  /** Gracefully disconnect. */
  async disconnect(): Promise<void> {
    const transport = this.transport;
    this.client = null;
    this.transport = null;
    if (transport) {
      this.logger.info("Disconnecting keep mcp");
      // The SDK owns and terminates its child process, including on timeout.
      await transport.close().catch((err) => this.logger.warn(`Closing keep mcp: ${err}`));
    }
  }

  /** Check if currently connected. */
  get connected(): boolean {
    return this.client !== null;
  }
}

/** Select timeout based on the state doc being invoked. */
export function timeoutForState(state?: string): number {
  if (!state) return DEFAULT_CALL_TIMEOUT_MS;

  switch (state) {
    // Hot path — agent is waiting
    case "get":
    case "find-deep":
    case "stats":
      return ASSEMBLE_TIMEOUT_MS;

    // Memory search — single find but may need embedding cold start
    case "memory-search":
      return WRITE_CALL_TIMEOUT_MS;

    // Write operations — may trigger background work
    case "put":
    case "tag":
    case "move":
    case "delete":
    case "undo":
      return WRITE_CALL_TIMEOUT_MS;

    // Multi-step query resolution
    case "query-resolve":
    case "query-branch":
    case "query-explore":
      return LONG_CALL_TIMEOUT_MS;

    // Compact / reflect
    case "openclaw-compact":
      return LONG_CALL_TIMEOUT_MS;

    default:
      return DEFAULT_CALL_TIMEOUT_MS;
  }
}

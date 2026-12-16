import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Client } from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio.js";
import { dirname, join, resolve } from "node:path";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const EXTENSION_DIR = dirname(fileURLToPath(import.meta.url));
const RULES_PATH = join(EXTENSION_DIR, "rules", "REPL.md");

interface ReplBridge {
  client: Client;
  transport: StdioClientTransport;
}

function buildServerLaunch(): { command: string; args: string[]; env: Record<string, string> } {
  const customCmd = process.env.PYTHON_REPL_MCP_COMMAND?.trim();
  const env: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (typeof v === "string") env[k] = v;
  }
  if (customCmd) {
    const extra = (process.env.PYTHON_REPL_MCP_ARGS || "").trim().split(/\s+/).filter(Boolean);
    return { command: customCmd, args: extra, env };
  }
  const repoRoot = resolve(EXTENSION_DIR, "..", "..");
  return {
    command: "uv",
    args: ["run", "--project", repoRoot, "python-repl", "mcp"],
    env,
  };
}

function formatToolResult(res: any): { content: Array<{ type: "text"; text: string }>; details?: unknown } {
  const text = Array.isArray(res?.content)
    ? res.content.map((c: any) => (c?.type === "text" ? String(c.text) : JSON.stringify(c))).join("\n")
    : String(res ?? "");
  return { content: [{ type: "text", text }], details: res?.structuredContent };
}

export default async function (pi: ExtensionAPI) {
  let bridge: ReplBridge | null = null;
  let connectPromise: Promise<ReplBridge> | null = null;
  let activeSessionId = "default";

  const ensureClient = async (): Promise<ReplBridge> => {
    if (bridge) return bridge;
    if (connectPromise) return connectPromise;
    connectPromise = (async () => {
      const launch = buildServerLaunch();
      const transport = new StdioClientTransport(launch);
      const client = new Client({ name: "python-repl-pi", version: "0.1.0" });
      await client.connect(transport);
      bridge = { client, transport };
      return bridge;
    })();
    try {
      return await connectPromise;
    } finally {
      connectPromise = null;
    }
  };

  const sessionKernel = (ctx: any): string => {
    const sid = ctx?.sessionManager?.getSessionId?.();
    if (typeof sid === "string" && sid.trim()) {
      activeSessionId = sid.trim();
    }
    return activeSessionId;
  };

  pi.on("session_start", async (_event: any, ctx: any) => {
    sessionKernel(ctx);
  });

  pi.on("before_agent_start", async (event: any, ctx: any) => {
    sessionKernel(ctx);
    let guidance = "";
    try {
      guidance = readFileSync(RULES_PATH, "utf-8").trim();
    } catch {
      guidance = "Use py_run for stateful Python, batch file reads/searches, and non-daemon bash.";
    }
    if (!guidance) return {};
    const prev = typeof event?.systemPrompt === "string" ? event.systemPrompt : "";
    return prev.includes("py_run") ? {} : { systemPrompt: `${prev}\n\n${guidance}`.trim() };
  });

  pi.on("session_compact", async (_event: any, ctx: any) => {
    try {
      const { client } = await ensureClient();
      const res = await client.callTool({
        name: "kernel_state",
        arguments: { action: "vars", kernel: sessionKernel(ctx), cwd: process.cwd() },
      });
      const text = formatToolResult(res).content[0]?.text;
      if (text) pi.appendEntry("python-repl-vars", { summary: text });
    } catch {
      // Non-fatal on compaction if kernel has not started yet.
    }
  });

  pi.on("session_shutdown", async (_event: any, ctx: any) => {
    if (!bridge) return;
    try {
      await bridge.client.callTool({
        name: "kernel_state",
        arguments: { action: "snapshot", kernel: sessionKernel(ctx), cwd: process.cwd() },
      });
    } catch {
      // Ignore snapshot errors on teardown.
    }
    try {
      await bridge.transport.close();
    } catch {
      // Ignore transport close errors.
    }
    bridge = null;
  });

  pi.registerTool({
    name: "py_run",
    label: "Python REPL Run",
    description:
      "Execute a persistent Python cell (top-level await, prebound read/edit/write/glob/grep/bash/repl.*). State persists per Pi session.",
    parameters: {
      type: "object",
      properties: {
        code: { type: "string", description: "Python source to execute in this session's persistent kernel." },
        timeout_seconds: { type: "number", description: "Execution timeout in seconds (default 60, max 150)." },
        cwd: { type: "string", description: "Optional working directory override." },
      },
      required: ["code"],
    },
    async execute(_toolCallId: string, params: Record<string, unknown>, _signal?: AbortSignal, _onUpdate?: unknown, ctx?: any) {
      const { client } = await ensureClient();
      const res = await client.callTool({
        name: "run",
        arguments: {
          code: params.code,
          ...(params.timeout_seconds !== undefined ? { timeout_seconds: params.timeout_seconds } : {}),
          cwd: typeof params.cwd === "string" && params.cwd ? params.cwd : process.cwd(),
          kernel: sessionKernel(ctx),
        },
      });
      return formatToolResult(res);
    },
  });

  pi.registerTool({
    name: "py_kernel_state",
    label: "Python Kernel State",
    description: "Manage or inspect the persistent Python kernel (list, vars, history, snapshot, restore, restart, reset).",
    parameters: {
      type: "object",
      properties: {
        action: {
          type: "string",
          enum: ["list", "vars", "history", "snapshot", "restore", "restart", "reset"],
        },
        cwd: { type: "string" },
      },
      required: ["action"],
    },
    async execute(_toolCallId: string, params: Record<string, unknown>, _signal?: AbortSignal, _onUpdate?: unknown, ctx?: any) {
      const { client } = await ensureClient();
      const res = await client.callTool({
        name: "kernel_state",
        arguments: {
          action: params.action,
          cwd: typeof params.cwd === "string" && params.cwd ? params.cwd : process.cwd(),
          kernel: sessionKernel(ctx),
        },
      });
      return formatToolResult(res);
    },
  });
}

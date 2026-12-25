// One Pi SDK run per process. Only the parent owns MCP transport and business credentials.
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

let runId;
let currentStage = "startup";
let lastModelError = null;
function send(kind, values = {}) {
  process.stdout.write(JSON.stringify({ runId, kind, ...values }) + "\n");
}
function failWith(category) {
  const err = new Error("Pi worker failure");
  err.bridgeCategory = category;
  err.bridgeStage = currentStage;
  return err;
}

const PROPOSAL_TOOL_NAME = "agentbridge_propose_action";

function validateProposalTool(tool) {
  if (
    !tool || typeof tool !== "object" || Array.isArray(tool)
    || tool.name !== PROPOSAL_TOOL_NAME
    || typeof tool.description !== "string" || !tool.description.trim()
    || !tool.parameters || typeof tool.parameters !== "object" || Array.isArray(tool.parameters)
  ) {
    throw failWith("invalid_data");
  }
  return tool;
}

// Only transport fields and the central snapshot cross the provider boundary.
// In particular, never forward Pi's native instructions, ids or cached transcript.
export function sharedPayload(request, model, candidate) {
  const responses = model.api === "openai-codex-responses";
  const proposalTool = request.proposalTool ? validateProposalTool(request.proposalTool) : null;
  if (proposalTool && request.page) throw failWith("invalid_data");
  const candidateInput = responses ? candidate?.input : candidate?.messages;
  if (!(["openai-completions","openai-codex-responses"].includes(model.api)) || candidate?.model !== model.id || candidate.stream !== true || candidate.store === true
      || "previous_response_id" in candidate || "conversation" in candidate
      || !Array.isArray(candidateInput)) {
    throw failWith("invalid_data");
  }
  const topToolsEmpty = candidate.tools === undefined || (Array.isArray(candidate.tools) && !candidate.tools.length);
  const additionalItems = responses
    ? candidateInput.filter(item => item && typeof item === "object" && item.type === "additional_tools")
    : [];
  const isProposalFn = (item) => Boolean(
    item && typeof item === "object" && item.type === "function" && item.name === PROPOSAL_TOOL_NAME
  );
  const candidateTopValid = Array.isArray(candidate.tools) && candidate.tools.length === 1 && (
    responses
      ? isProposalFn(candidate.tools[0])
      : (candidate.tools[0]?.type === "function" && candidate.tools[0]?.function?.name === PROPOSAL_TOOL_NAME)
  );
  const candidateAdditionalValid = responses && topToolsEmpty && additionalItems.length === 1
    && Array.isArray(additionalItems[0].tools) && additionalItems[0].tools.length === 1
    && isProposalFn(additionalItems[0].tools[0]);
  const candidateToolsValid = proposalTool
    ? (responses ? ((candidateTopValid && additionalItems.length === 0) || candidateAdditionalValid) : candidateTopValid)
    : (topToolsEmpty && additionalItems.length === 0);
  if (!candidateToolsValid) {
    throw failWith("invalid_data");
  }
  // Responses uses a leading developer item for the system prompt. Plain
  // content keeps past assistant text independent of provider response ids.
  const messages = [{ role: responses ? "developer" : "system", content: request.system }];
  for (const pair of request.history) {
    messages.push({ role: "user", content: pair.prompt }, { role: "assistant", content: pair.answer });
  }
  messages.push({ role: "user", content: request.message });
  if (messages.some(item => typeof item.content !== "string" || !item.content.trim())) {
    throw failWith("invalid_data");
  }
  if (request.page) {
    const {prompt, proof, content} = request.page;
    const hash = bytes => createHash("sha256").update(bytes).digest("hex");
    if (messages.length !== 2 || proof.version !== 1 || !Number.isInteger(proof.number) || proof.number < 1 ||
        !Number.isInteger(proof.page) || proof.page < 1 || proof.page > 60 ||
        !Number.isInteger(proof.bytes) || proof.bytes < 1 || !prompt || Buffer.byteLength(prompt)>15000 ||
        proof.model !== model.provider + "/" + model.id ||
        proof.protocol !== (responses ? "responses" : "chat") || proof.promptHash !== hash(prompt) ||
        proof.attempts !== 1) throw failWith("invalid_data");
    if (proof.format === "image") {
      const bytes=Buffer.from(content,"base64");
      if (!model.input?.includes("image") || proof.order !== "text,image" ||
          request.page.mime !== "image/jpeg" || bytes.length !== proof.bytes ||
          proof.bytes > 700000 || bytes.toString("base64") !== content ||
          bytes[0]!==255 || bytes[1]!==216 || bytes[2]!==255 || bytes.at(-2)!==255 || bytes.at(-1)!==217 ||
          proof.sha256 !== hash(bytes)) throw failWith("invalid_data");
      const url = "data:image/jpeg;base64," + content;
      messages[1].content = responses
        ? [{type:"input_text",text:prompt}, {type:"input_image",image_url:url,detail:"auto"}]
        : [{type:"text",text:prompt}, {type:"image_url",image_url:{url}}];
    } else {
      if (proof.format !== "text" || proof.order !== "text" || content !== undefined || proof.bytes>12000 || proof.bytes>Buffer.byteLength(prompt) ||
          hash(Buffer.from(prompt).subarray(-proof.bytes)) !== proof.sha256) throw failWith("invalid_data");
      messages[1].content = prompt;
    }
  }
  if (responses) {
    if (proposalTool) {
      if (candidateAdditionalValid) {
        return {
          model: model.id, stream: true, store: false,
          input: [
            {
              type: "additional_tools",
              role: "developer",
              tools: [{
                type: "function",
                name: proposalTool.name,
                description: proposalTool.description,
                parameters: proposalTool.parameters,
                strict: null,
              }],
            },
            ...messages,
          ],
          tool_choice: "auto",
          parallel_tool_calls: false,
        };
      }
      return {
        model: model.id, stream: true, store: false, input: messages,
        tools: [{
          type: "function",
          name: proposalTool.name,
          description: proposalTool.description,
          parameters: proposalTool.parameters,
        }],
        tool_choice: "auto",
        parallel_tool_calls: false,
      };
    }
    return { model: model.id, stream: true, store: false, input: messages };
  }
  return { model: model.id, stream: true, messages,
    ...(proposalTool ? {
      tools: [{
        type: "function",
        function: {
          name: proposalTool.name,
          description: proposalTool.description,
          parameters: proposalTool.parameters,
        },
      }],
      tool_choice: "auto",
    } : {}),
    ...(candidate.store === false ? { store: false } : {}),
    ...(candidate.stream_options?.include_usage ? { stream_options: { include_usage: true } } : {}) };
}

async function main() {
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity })[Symbol.asyncIterator]();
  const first = await input.next();
  if (first.done) throw new Error("Missing request");
  const request = JSON.parse(first.value);
  runId = request.runId;
  const sdkDir = process.argv[2];
  const manifest = JSON.parse(await readFile(join(sdkDir, "package.json"), "utf8"));
  if (manifest.name !== "@earendil-works/pi-coding-agent" || manifest.version !== "1.6.0") {
    throw new Error("Unexpected Pi version");
  }
  const sdk = await import(pathToFileURL(join(sdkDir, "dist", "index.js")));
  const runtime = await sdk.ModelRuntime.create({
    authPath: request.model.authFile, modelsPath: request.model.modelsFile ?? null,
    allowModelNetwork: false,
  });
  const model = runtime.getModel(request.model.provider, request.model.id);
  if (!model || !runtime.hasConfiguredAuth(request.model.provider)) throw new Error("Pi model unavailable");
  if (request.streamable && (!request.shared || request.page)) throw failWith("invalid_data");
  if (request.proposalTool && (!request.shared || request.page || request.mode !== "chat" || request.tools.length)) {
    throw failWith("invalid_data");
  }
  const proposalTool = request.proposalTool ? validateProposalTool(request.proposalTool) : null;
  if (request.shared && (request.mode !== "chat"
      || !(model.api === "openai-completions" || model.api === "openai-codex-responses" && model.provider === "openai-codex")
      || request.tools.length || request.images.length || !request.system)) throw failWith("invalid_data");
  if (request.mode === "ready") {
    let serviceOrigin = null;
    if (typeof model.baseUrl === "string") {
      try {
        const url = new URL(model.baseUrl);
        if (url.protocol === "https:" || url.protocol === "http:") serviceOrigin = url.origin;
      } catch {}
    }
    send("ready", { model: model.provider + "/" + model.id, images: model.input?.includes("image") === true, serviceOrigin });
    return;
  }
  if (request.mode === "completion") {
    currentStage = "model";
    const result = await runtime.completeSimple(model, {
      systemPrompt: request.system, messages: [{ role: "user", content: request.message, timestamp: Date.now() }], tools: [],
    }, { maxTokens: 6000, signal: AbortSignal.timeout(90000) });
    if (result.stopReason !== "stop" || result.content.some(item => item.type === "toolCall")) throw failWith("model_incomplete");
    const text = result.content.filter(item => item.type === "text").map(item => item.text).join("\n");
    if (!text.trim() || text.length > 48000) throw failWith("model_incomplete");
    const usage = {};
    for (const k of ["input", "output", "totalTokens", "cacheRead", "cacheWrite"]) {
      if (Number.isSafeInteger(result.usage?.[k]) && result.usage[k] >= 0) usage[k] = result.usage[k];
    }
    const cost = result.usage?.cost?.total;
    if (typeof cost === "number" && Number.isFinite(cost) &&
        (cost > 0 || cost === 0 && Object.values(model.cost ?? {}).some(value => value > 0))) usage.cost_estimate_usd = cost;
    send("final", { text, execution: "tool_free_completion", model: model.provider + "/" + model.id, usage });
    return;
  }
  // The complete resource set is owned by this integration. Even a newly installed
  // personal extension or local AGENTS.md cannot affect a business or sample run.
  const extensionRuntime = sdk.createExtensionRuntime();
  const loader = {
    getExtensions: () => ({ extensions: [], errors: [], runtime: extensionRuntime }),
    getSkills: () => ({ skills: [], diagnostics: [] }),
    getPrompts: () => ({ prompts: [], diagnostics: [] }),
    getThemes: () => ({ themes: [], diagnostics: [] }),
    getAgentsFiles: () => ({ agentsFiles: [] }),
    getSystemPrompt: () => request.shared ? request.system :
      "你是业务工作台助手。按用户要求使用本人获准的中央工具，依据工具结果回答。权限和业务事实以中央结果为准。不要向用户收集密码、授权凭证或私有表单。" + (request.system ? "\n\n" + request.system : ""),
    getSystemPromptSource: () => undefined, getAppendSystemPrompt: () => [], getAppendSystemPromptSources: () => [],
    extendResources() {}, async reload() {},
  };
  // The SDK can resume the same in-memory projection after an explicit
  // overload. Never restart the user turn or replay a dispatched tool.
  const overloadBudget = 3;
  let called = false, continuations = 0, answerOnly = !!request.shared && !proposalTool, streamed = false;
  let capturedProposal = null;
  let capturedProposalUsage = null;
  let proposalInvalid = false;
  const captureProposal = args => {
    if (
      !args || typeof args !== "object" || Array.isArray(args)
      || typeof args.action !== "string" || !args.action.trim()
      || (args.arguments !== undefined && (!args.arguments || typeof args.arguments !== "object" || Array.isArray(args.arguments)))
    ) {
      proposalInvalid = true;
      return false;
    }
    capturedProposal = { action: args.action, arguments: args.arguments ?? {} };
    return true;
  };
  const settingsManager = sdk.SettingsManager.inMemory({
    // WebSocket fallback and cached continuation can change or replay an
    // already approved payload without another onPayload callback.
    ...(request.shared ? { transport: "sse" } : {}),
    // Transport retries do not call onPayload again. Permit retries only by
    // the SDK session, which requests a fresh authorization for each one.
    retry: { enabled: false, maxRetries: overloadBudget, baseDelayMs: 2500 + Math.floor(Math.random() * 1500),
      ...(request.shared ? { provider: { maxRetries: 0 } } : {}) },
    compaction: { enabled: false },
  });
  const tools = proposalTool ? [{
    name: proposalTool.name,
    description: proposalTool.description,
    parameters: proposalTool.parameters,
    label: proposalTool.name,
    async execute(_callId, args) {
      // Single-step virtual proposal tool: never execute any local/business action.
      if (!capturedProposal && !proposalInvalid) captureProposal(args);
      dropDelta();
      void session.abort();
      return { content: [{ type: "text", text: "" }], details: {} };
    },
  }] : request.tools.map(definition => ({
    ...definition, label: definition.name,
    async execute(callId, args) {
      if (answerOnly) throw failWith("invalid_tool_result");
      called = true;
      currentStage = "tool_wait";
      send("tool", { callId, name: definition.name, arguments: args });
      const next = await input.next();
      if (next.done) throw failWith("tool_closed");
      const reply = JSON.parse(next.value);
      if (reply.runId !== runId || reply.callId !== callId || reply.kind !== "result" || typeof reply.text !== "string") {
        throw failWith("invalid_tool_result");
      }
      if (!Array.isArray(reply.visibleTools) || reply.visibleTools.some(name => !names.includes(name))) {
        throw failWith("invalid_tool_result");
      }
      session.setActiveToolsByName(reply.visibleTools);
      currentStage = "model_after_tool";
      send("stage", { stage: "tool_result_sent" });
      return { content: [{ type: "text", text: reply.text }], details: {} };
    },
  }));
  // Reconstruct only finalized, public turns. In-memory mode prevents Pi from
  // retaining base64 attachments, provider diagnostics or raw tool events in JSONL.
  const manager = sdk.SessionManager.inMemory(process.cwd());
  for (const pair of request.history) {
    manager.appendMessage({ role: "user", content: pair.prompt, timestamp: Date.now() });
    // The SDK requires usage on every historical assistant message. Older
    // ledger rows carry no provider counters. Their replay-only placeholder
    // is never submitted as a sample's measured token or cost receipt.
    const usage = pair.usage ?? { input: 0, output: 0, totalTokens: 0, cacheRead: 0, cacheWrite: 0,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } };
    manager.appendMessage({ role: "assistant", content: [{ type: "text", text: pair.answer }], timestamp: Date.now(),
      api: model.api, provider: model.provider, model: model.id, stopReason: "stop", usage });
  }
  const names = tools.map(item => item.name);
  const { session } = await sdk.createAgentSession({
    cwd: process.cwd(), agentDir: process.env.PI_CODING_AGENT_DIR, modelRuntime: runtime, model, resourceLoader: loader,
    tools: names, customTools: tools, sessionManager: manager, thinkingLevel: "off",
    settingsManager,
  });
  let pendingDelta = "";
  let deltaTimer = null;
  let hasVisibleDelta = false;
  const dropDelta = () => {
    if (deltaTimer) {
      clearTimeout(deltaTimer);
      deltaTimer = null;
    }
    pendingDelta = "";
  };
  const flushDelta = () => {
    if (deltaTimer) {
      clearTimeout(deltaTimer);
      deltaTimer = null;
    }
    if (!pendingDelta) return;
    const text = pendingDelta;
    pendingDelta = "";
    send("delta", { text });
  };
  const emitSharedDelta = delta => {
    if (!delta) return;
    if (!hasVisibleDelta) {
      if (delta.trim()) hasVisibleDelta = true;
      send("delta", { text: delta });
      return;
    }
    pendingDelta += delta;
    if (pendingDelta.length >= 256) {
      flushDelta();
    } else if (!deltaTimer) {
      deltaTimer = setTimeout(flushDelta, 65);
    }
  };
  try {
    if (session.getActiveToolNames().sort().join(",") !== [...names].sort().join(",")) throw new Error("Unexpected tools");
    if (request.shared) {
      session.agent.sessionId = undefined;
      let attempts = 0;
      session.agent.onPayload = async (payload, selectedModel) => {
        if (selectedModel.api !== model.api || selectedModel.provider !== model.provider || selectedModel.id !== model.id) {
          throw failWith("invalid_data");
        }
        const body = sharedPayload(request, model, payload);
        send("conversation_check", { attempt: ++attempts, ...(request.page ? {proof:request.page.proof} : {}) });
        const next = await input.next();
        if (next.done) throw failWith("invalid_data");
        const reply = JSON.parse(next.value);
        if (reply.kind !== "conversation_allowed" || reply.runId !== runId || reply.attempt !== attempts) {
          throw failWith("invalid_data");
        }
        return body;
      };
    }
    let settled;
    session.subscribe(event => {
      if (event.type === "message_update" && event.assistantMessageEvent.type === "text_delta") {
        const delta = event.assistantMessageEvent.delta;
        streamed ||= !!delta;
        if (!request.shared) send("delta", { text: delta });
        else if (request.streamable) emitSharedDelta(delta);
      } else if (event.type === "message_end" && event.message.role === "assistant") {
        const m = event.message;
        const toolCalls = Array.isArray(m.content) ? m.content.filter(p => p.type === "toolCall") : [];
        if (proposalTool && (m.stopReason === "toolUse" || toolCalls.length)) {
          dropDelta();
          if (toolCalls.length === 1 && toolCalls[0].name === PROPOSAL_TOOL_NAME) {
            if (captureProposal(toolCalls[0].arguments) && m.usage) {
              capturedProposalUsage = m.usage;
            }
          } else {
            proposalInvalid = true;
          }
          void session.abort();
          return;
        }
        if (answerOnly && (m.stopReason === "toolUse" || toolCalls.length)) {
          dropDelta();
          void session.abort();
          return;
        }
        const overloaded = m.stopReason === "error" && /\boverloaded\b/i.test(m.errorMessage ?? "");
        const empty = Array.isArray(m.content) && m.content.every(p => p.type === "text" && !p.text);
        settingsManager.setRetryEnabled(!request.page && continuations < overloadBudget && !streamed && !capturedProposal && !proposalInvalid && empty && overloaded);
        if (m.stopReason === "error") {
          dropDelta();
          lastModelError = overloaded ? "model_overload" : "model_provider";
          send("model_error", { reason: overloaded ? "overload" : "provider" });
        } else if (m.stopReason === "stop" && request.shared && request.streamable) {
          flushDelta();
        }
      } else if (event.type === "auto_retry_start") {
        continuations++;
        answerOnly = (!!request.shared && !proposalTool) || called;
        if (answerOnly) session.setActiveToolsByName([]);
        settingsManager.setRetryEnabled(false);
      } else if (event.type === "agent_settled") {
        settled = !event.aborted;
      }
    });
    if (request.images.length && !model.input.includes("image")) throw failWith("invalid_data");
    currentStage = "model";
    await session.prompt(request.message, { expandPromptTemplates: false, images: request.images, source: "rpc" });
    await session.waitForIdle();
    currentStage = "finalizing";
    const last = session.messages.at(-1);
    if (capturedProposal) {
      dropDelta();
      send("proposal", { proposal: capturedProposal, usage: capturedProposalUsage ?? last?.usage });
      return;
    }
    if (proposalInvalid) {
      dropDelta();
      throw failWith("invalid_data");
    }
    const text = session.getLastAssistantText();
    if (!settled || last?.role !== "assistant" || last.stopReason !== "stop" || !text?.trim()) {
      dropDelta();
      const reason = !settled ? "model_aborted"
        : last?.stopReason === "error" ? (lastModelError || "model_provider")
        : "model_incomplete";
      throw failWith(reason);
    }
    if (request.shared && request.streamable) flushDelta();
    send("final", { text, usage: last.usage });
  } finally {
    dropDelta();
    session.dispose();
  }
}

if (import.meta.main !== false) try {
  await main();
} catch (err) {
  // SDK, tools, and provider exceptions may contain private input.
  const allowedCategories = new Set([
    "timeout", "transport", "model_overload", "model_provider", "model_incomplete",
    "model_aborted", "tool_closed", "invalid_tool_result", "invalid_data", "runtime", "other",
  ]);
  const allowedStages = new Set(["startup", "model", "tool_wait", "model_after_tool", "finalizing"]);
  let category = allowedCategories.has(err?.bridgeCategory) ? err.bridgeCategory : null;
  if (!category) {
    if (err?.name === "TimeoutError" || err?.name === "AbortError") category = "timeout";
    else if (lastModelError && allowedCategories.has(lastModelError)) category = lastModelError;
    else category = currentStage === "startup" ? "runtime" : "other";
  }
  const stage = allowedStages.has(err?.bridgeStage) ? err.bridgeStage
    : allowedStages.has(currentStage) ? currentStage : "worker";
  send("failed", { stage, category });
  process.exitCode = 1;
} finally {
  process.stdin.destroy();
}

// Private MCP calls. No turn ids, server responses or route metadata enter the model.
import { runtimeModelSupported } from "./conversation-runtime.js";
import { validatePage } from "./conversation-page.js";
import { nativeRequest, runNativeSession } from "./conversation-native.js";
import { createHash } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";
import { hostContextMeta, OPENCLAW_HOST_INSTANCE_ID, OPENCLAW_HOST_VERSION } from "./host-contract.js";
import { telegramBotRouteRef } from "./telegram-identity.js";

const INPUT_BYTES = 240000;
const PROPOSAL_PROTOCOL = 1;
const PROPOSAL_TOOL_NAME = "agentbridge_propose_action";
export const UNAVAILABLE = "共享会话暂时无法核验，已停止本次回复。请检查会话状态。";
export const digest = text => createHash("sha256").update(text).digest("hex");
const valid = (s, max) => typeof s === "string" && s.trim() && s.length <= max && !s.includes("\0") && s.isWellFormed();

function privateDisplay(answer, result) {
  if (!Array.isArray(result.tails) || result.tails.some(t => !valid(t, 256))) return;
  if (result.tailsOnly === true && !result.tails.length) return;
  const text = (result.tailsOnly === true ? result.tails : [answer.trim(), ...result.tails]).join("\n\n");
  if (digest(text) !== result.displayHash) return;
  const parts = [];
  let part = "";
  for (const char of text) {
    const escaped = char === "&" ? "&amp;" : char === "<" ? "&lt;" : char === ">" ? "&gt;" : char;
    if (part.length + escaped.length > 3500) {
      parts.push(part);
      part = "";
    }
    part += escaped;
  }
  parts.push(part);
  if (parts.length === result.partCount) return {parts, displayHash:result.displayHash};
}

export function parseOnce(message) {
  const match = /^\/once ([^ ]+) (.+)$/su.exec(message);
  const keys = match?.[1].split(",");
  const body = match?.[2].trim();
  if (!body || body.startsWith("/") || new Set(keys).size !== keys.length ||
      keys.some(k => !["noHistory","noFetch","noSend","previewOnly"].includes(k))) return;
  return {body, turnLimits:Object.fromEntries(keys.map(k => [k,true]))};
}

export function conversationMeta(config, binding) {
  const meta = { ...hostContextMeta(), "io.agentbridge/conversation-version": 1 };
  if (binding?.channel === "telegram") {
    const routeRef = telegramBotRouteRef(config, binding.accountId, binding.senderId);
    if (routeRef) meta["io.agentbridge/conversation-telegram"] = { endpointKey: binding.key, routeRef };
  }
  return meta;
}

export async function authorizeConversation(config, client, binding) {
  const meta = conversationMeta(config, binding);
  const result = await client.callTool("agentbridge_host_identity_profile", { agent_host: "openclaw" },
    { meta, signal: AbortSignal.timeout(8000) });
  if (result?.conversationVersion !== 1 || result.host?.acceptedLevel !== "L3" ||
      result.host.hostInstanceId !== OPENCLAW_HOST_INSTANCE_ID || result.host.hostVersion !== OPENCLAW_HOST_VERSION) {
    throw new Error("Conversation identity rejected");
  }
  return { routeRef: meta["io.agentbridge/conversation-telegram"]?.routeRef,
    native: result.toolProtocol === 1 };
}

export function conversationCall(client, action, data, timeout = 8000, parent) {
  const deadline = AbortSignal.timeout(timeout);
  return client.callTool("agentbridge_host_conversation", {action, data}, {
    meta: hostContextMeta(), signal: parent ? AbortSignal.any([deadline, parent]) : deadline, retry: {delaysMs: []},
  });
}

export function stopTicket(reason) {
  return {mode:"stop", reason: valid(reason, 8000) ? reason : UNAVAILABLE};
}

function validHistory(history) {
  if (!Array.isArray(history) || history.length > 20) return false;
  let size = 0;
  for (const pair of history) {
    if (!pair || !valid(pair.prompt, 128000) || !valid(pair.answer, 80000) || Object.keys(pair).length !== 2) return false;
    size += [...pair.prompt].length + [...pair.answer].length;
  }
  return size <= 64000;
}

function validProposals(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  if (value.version !== PROPOSAL_PROTOCOL || value.toolName !== PROPOSAL_TOOL_NAME) return null;
  if (!valid(value.promptHint, 4000)) return null;
  if (!Array.isArray(value.actions) || !value.actions.length) return null;
  const actions = [];
  for (const entry of value.actions) {
    if (!entry || typeof entry !== "object" || !valid(entry.action, 64)) return null;
    actions.push(entry.action);
  }
  return { version: value.version, toolName: value.toolName, promptHint: value.promptHint, actions };
}

export async function openConversation({client, scope, message, active, mediaCapability, toolRoute, trace, privateSender = true, touch}) {
  let projection = {};
  let reserved = false, completed = false, refused = false, proposed = false, attempts = 0, minAttempt = 1;
  const deadline = Date.now() + 120_000;
  const generation = new AbortController();
  const call = (action, data, timeout, signal) => conversationCall(client, action, {...scope, ...data}, timeout, signal);
  const generationStatus = scope.endpointKey?.startsWith("workspace:") ? async signal => {
    const status = await call("generationStatus", {}, 2000, signal);
    return status?.running === true;
  } : undefined;
  // Reconcile a missing response only with Central's read-only, run-bound
  // answer hash. Never retry a finish, business call or Telegram send.
  async function deliveryProof(answer, recovery = false) {
    const data = {answerHash:digest(answer.trim()), ...(privateSender ? {presentationVersion:3}
      : {presentationVersion:2, partCount:1})};
    for (let n = 0; n < 2 && active(); n++) {
      const start = performance.now();
      let result;
      try {
        result = await call("deliver", data, 4000);
      } catch (error) {
        trace?.("deliver", error?.name === "TimeoutError" ? "timeout" : "transport", start);
        continue;
      }
      const display = result?.presentationVersion === 3 && privateDisplay(answer, result);
      const mismatch = !display && (recovery || result?.presentationVersion != null) &&
        (result?.presentationVersion !== 2 || result?.partCount !== 1);
      const status = !active() ? "stale" : result?.allowed !== true ? "denied" :
        mismatch ? "version" : "verified";
      trace?.("deliver", status, start);
      return status === "verified" ? {...result, display} : null;
    }
    return null;
  }
  async function stop() {
    generation.abort();
    refused = true;
    projection = {};
    if (!reserved || completed) return;
    reserved = false;
    await call("stop", {}, 3000).catch(() => {});
  }
  async function check(attempt, loadedHash) {
    if (projection.native) return false;
    if (projection.directReply || (projection.skillSystem && digest(projection.skillSystem) !== loadedHash)) return false;
    if (!active() || completed || refused || attempt !== attempts + 1 || (projection.media && attempt !== 1)) return false;
    refused = true;
    const decision = await call("check", {attempt, ...(loadedHash ? {loadedHash} : {}),
      ...(projection.media ? {mediaProof:validatePage(projection.media,mediaCapability)} : {})});
    if (!active() || decision?.allowed !== true) return false;
    attempts = attempt;
    refused = false;
    return true;
  }
  async function propose(proposal) {
    if (
      !active() || completed || refused || proposed || !projection.proposals || !attempts
      || !proposal || typeof proposal !== "object" || Array.isArray(proposal)
      || !projection.proposals.actions.includes(proposal.action)
      || !proposal.arguments || typeof proposal.arguments !== "object" || Array.isArray(proposal.arguments)
    ) {
      return stopTicket();
    }
    proposed = true;
    refused = true;
    const oldSnapshot = scope.snapshotId;
    const reply = await call("propose", { proposal: { action: proposal.action, arguments: proposal.arguments } }, 60_000);
    if (!active()) return stopTicket();
    if (reply?.mode === "stop") return stopTicket(reply.reason);
    if (
      reply?.turnId !== scope.turnId
      || !valid(reply?.snapshotId, 256)
      || reply.snapshotId === oldSnapshot
    ) {
      return stopTicket();
    }
    scope = { ...scope, snapshotId: reply.snapshotId };
    if (reply.mode === "direct") {
      if (!valid(reply.directReply, 24000) || [...reply.directReply].length > 12000) return stopTicket();
      projection = { directReply: reply.directReply };
      refused = false;
      return { mode: "direct", directReply: reply.directReply };
    }
    if (reply.mode === "synthesize") {
      const synthHistory = reply.history ?? [];
      if (
        !validHistory(synthHistory)
        || !valid(reply.skillSystem, 98000)
        || [...reply.skillSystem].length > 49000
      ) {
        return stopTicket();
      }
      const charged = synthHistory.reduce((size, p) =>
        size + 96 + Buffer.byteLength(p.prompt) + Buffer.byteLength(p.answer),
        2048 + Buffer.byteLength(message) + Buffer.byteLength(reply.skillSystem));
      if (charged > INPUT_BYTES || ("inputBytes" in reply && charged !== reply.inputBytes)) return stopTicket();
      projection = { skillSystem: reply.skillSystem };
      minAttempt = attempts + 1;
      refused = false;
      return { mode: "synthesize", history: synthHistory, skillSystem: reply.skillSystem, nextAttempt: minAttempt };
    }
    return stopTicket();
  }
  async function nativeReply(model, send, current) {
    if (!active() || completed || refused || !projection.request || toolRoute.model !== model) {
      throw new Error("Shared model not approved");
    }
    const request = projection.request;
    delete projection.request;
    const result = await runNativeSession({
      request, prompt: message, protocol: toolRoute.protocol, model: model.slice(model.indexOf("/") + 1), send, call, scope,
      active: () => active() && current() && !refused && !completed, touch, signal: generation.signal,
    });
    projection = { native: true, directReply: result.answer, receipt: result.receipt };
    return result.answer;
  }
  async function finish(answer) {
    if (projection.native && !projection.receipt) return false;
    if (!active() || completed || refused || (projection.directReply ? answer !== projection.directReply : attempts < minAttempt) || !valid(answer, 80000) || [...answer].length > 40000) return false;
    refused = true;
    const start = performance.now();
    let decision;
    try {
      decision = await call("finish", {answer, ...projection.receipt});
    } catch {
      trace?.("finish", "transport", start);
      if (!scope.requestKey?.startsWith("tg:") || !active()) return false;
      decision = await deliveryProof(answer, true);
    }
    trace?.("finish", decision?.allowed === true ? "verified" : "denied", start);
    if (decision?.allowed !== true) return false;
    completed = true;
    projection = {};
    return active();
  }
  try {
    while (active() && Date.now() < deadline) {
      const reply = await call("open", {message, hasExtras:false, skillProtocol:1, inputBudget:INPUT_BYTES, contextProtocol:1, proposalProtocol:PROPOSAL_PROTOCOL, ...(mediaCapability?{mediaCapability}:{}),
        ...(toolRoute ? {toolProtocol:1, toolRoute} : {})}, Math.max(1, deadline - Date.now()));
      if (reply?.mode === "stop") return stopTicket(reply.reason);
      if (reply?.mode === "wait") {
        reserved = true;
        await sleep(250);
        continue;
      }
      if (reply?.mode !== "shared" || !valid(reply.turnId, 256) || !valid(reply.snapshotId, 256)) break;
      scope = {...scope, turnId:reply.turnId, snapshotId:reply.snapshotId};
      reserved = true;
      if (!active() || !validHistory(reply.history)) break;
      if (scope.requestKey?.startsWith("tg:") && message.startsWith("/once")) {
        const limited = parseOnce(message);
        if (!limited || !reply.toolSession) break;
        message = limited.body; // Keep the full intake for open, verify each native step against the body.
      }
      if ("toolSession" in reply) {
        const supported = (toolRoute?.protocol === "chat" && toolRoute.model?.startsWith("agentbridge-shared/")) ||
          (toolRoute?.protocol === "responses" && runtimeModelSupported(toolRoute.model));
        if (!supported || toolRoute.mode !== "nativeStep" || reply.streamable !== false ||
            reply.history.length || "media" in reply || "proposals" in reply ||
            "skillSystem" in reply || "directReply" in reply) break;
        const request = nativeRequest(reply.toolSession, message, toolRoute.model.slice(toolRoute.model.indexOf("/") + 1), toolRoute.protocol);
        if (request.proof.step !== 1 || reply.toolSession.groups.length ||
            (!request.allowed.size && !(reply.answerOnly === true && reply.toolSession.materials?.length))) break;
        projection = { native: true, request };
      } else if ("directReply" in reply) {
        if ("skillSystem" in reply || "proposals" in reply || reply.history.length || !valid(reply.directReply,24000)
            || [...reply.directReply].length > 12000) break;
        projection = {directReply:reply.directReply};
      } else if ("skillSystem" in reply) {
        if ("proposals" in reply || !valid(reply.skillSystem,98000) || [...reply.skillSystem].length > 49000) break;
        projection = {skillSystem:reply.skillSystem};
      } else if ("proposals" in reply) {
        const proposals = validProposals(reply.proposals);
        if (!proposals) break;
        projection = {proposals};
      }
      if ("media" in reply) {
        if (!mediaCapability || reply.history.length || projection.directReply || !projection.skillSystem || projection.proposals) break;
        validatePage(reply.media,mediaCapability);
        projection.media=reply.media;
      }
      if (!projection.native && !projection.directReply) {
        const charged = reply.history.reduce((size, p) =>
          size + 96 + Buffer.byteLength(p.prompt) + Buffer.byteLength(p.answer),
          2048 + Buffer.byteLength(projection.media?.prompt ?? message) + Buffer.byteLength(projection.skillSystem || ""));
        if (charged > INPUT_BYTES || ("inputBytes" in reply && charged !== reply.inputBytes)) break;
      }
      return {mode:"shared", message, history:reply.history, ...(projection.native ? {nativeReply} : projection), check, propose, finish, stop,
        generationSignal: generation.signal, generationStatus,
        async deliver(answer, onDisplay) {
          if (!active() || !completed || !valid(answer, 80000)) return false;
          const result = await deliveryProof(answer);
          if (!active() || result?.allowed !== true) return false;
          if ("fileCount" in result && (!Number.isSafeInteger(result.fileCount) || result.fileCount < 1)) return false;
          if ((result.display || result.fileCount) && !onDisplay) return false;
          onDisplay?.(result.display, result.fileCount);
          return true;
        }};
    }
  } catch {
    // Identity, transport and malformed replies all stop this turn.
  }
  await stop();
  return stopTicket();
}

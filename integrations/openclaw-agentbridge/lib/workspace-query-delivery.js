import { createHash, randomUUID } from "node:crypto";
import { closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, readdirSync, realpathSync, renameSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import os from "node:os";
import path from "node:path";
import { unlink } from "node:fs/promises";
import { hostContextMeta } from "./host-contract.js";
import { normalizeTrustedResultView, resultViewPresentation } from "./result-view.js";
import { canonicalTelegramAccount, sameTelegramAccount, telegramBotRouteRef } from "./telegram-identity.js";

import { taskNotificationMode, taskNotificationPayload, validTaskNotification } from "./task-notification.js";
import { workspaceMediaMode, materializeWorkspaceMedia } from "./telegram-media-delivery.js";

function deliveryTool(record) {
  return record.deliveryMode === workspaceMediaMode ? "agentbridge_host_workspace_media_delivery"
    : record.deliveryMode === taskNotificationMode ? "agentbridge_host_notification_delivery" : "agentbridge_host_workspace_result_view";
}
const active = new Set();
const digest = value => createHash("sha256").update(value).digest("hex");

async function telegramEditor() {
  // Resolve the bundled Telegram runtime from this Gateway, not the workspace.
  const gateway = createRequire(realpathSync(process.argv[1]));
  const sdk = gateway.resolve("openclaw/plugin-sdk/telegram-account");
  return (await import(new URL("../extensions/telegram/runtime-api.js", pathToFileURL(sdk)).href)).editMessageTelegram;
}

export async function closeReceiptedCards(store, record, cards, text, cfg, current, editor = telegramEditor) {
  if (!Array.isArray(cards) || !record.botRouteRef || !record.credentialRef ||
      !(record.deliveryMode === "workspace_text_v2" || record.notificationKind === "public_status")) return;
  const seen = new Set();
  for (const card of cards) {
    if (!Number.isSafeInteger(card?.messageId) || card.messageId <= 0 || seen.has(card.messageId) ||
        typeof card.deliveryId !== "string" || !/^[a-f0-9-]{36}$/.test(card.deliveryId)) continue;
    const prior = store.prior({endpointKey:record.endpointKey,deliveryId:card.deliveryId}).filter(r =>
      r.outcome === "sent" && r.deliveryMode === taskNotificationMode && r.notificationKind === "trusted_interaction" &&
      r.receipt === card.messageId && r.deliveryId === card.deliveryId && r.endpointId === record.endpointId &&
      r.credentialRef === record.credentialRef && r.botRouteRef === record.botRouteRef &&
      r.chatId === record.chatId && sameTelegramAccount(r.accountId, record.accountId) &&
      (!record.sourceTaskId || record.sourceTaskId === r.sourceTaskId));
    if (prior.length !== 1) continue;
    const edit = await editor();
    if (!current()) return;
    seen.add(card.messageId);
    await edit(record.chatId, card.messageId, text, {cfg:singleAttemptConfig(cfg), accountId:record.accountId,
      editMode:"text", linkPreview:false, buttons:[], retry:{attempts:1}});
  }
}

// This journal contains routing evidence and receipts, never message bodies,
// credentials or short-lived result links. A send boundary survives a restart;
// it is deliberately not a queue that can replay an uncertain Telegram POST.
export class WorkspaceQueryReceiptStore {
  constructor(directory) { this.directory = directory; }
  folder(bindingKey, settled = false) { return path.join(this.directory, digest(bindingKey), settled ? "settled" : "pending"); }
  file(record, settled = false) { return path.join(this.folder(record.endpointKey, settled), `${digest(record.deliveryId)}.${record.attemptCount}.json`); }
  read(record) {
    for (const settled of [false, true]) {
      try { return JSON.parse(readFileSync(this.file(record, settled), "utf8")); }
      catch (error) { if (error.code !== "ENOENT") throw error; }
    }
    return null;
  }
  reserve(record) {
    if (this.read(record)) return false;
    const file = this.file(record);
    durableDirectory(path.dirname(file));
    let fd;
    try { fd = openSync(file, "wx", 0o600); }
    catch (error) { if (error.code === "EEXIST") return false; throw error; }
    try { writeFileSync(fd, JSON.stringify(record)); fsyncSync(fd); }
    finally { closeSync(fd); }
    syncDirectory(path.dirname(file));
    return true;
  }
  save(record) {
    const file = this.file(record), temporary = `${file}.${randomUUID()}.tmp`;
    const fd = openSync(temporary, "wx", 0o600);
    try { writeFileSync(fd, JSON.stringify(record)); fsyncSync(fd); }
    finally { closeSync(fd); }
    renameSync(temporary, file);
    syncDirectory(path.dirname(file));
  }
  settle(record) {
    const target = this.file(record, true);
    durableDirectory(path.dirname(target));
    renameSync(this.file(record), target);
    syncDirectory(path.dirname(target));
    syncDirectory(path.dirname(this.file(record)));
  }
  pending(bindingKey) {
    let names;
    try { names = readdirSync(this.folder(bindingKey)); }
    catch (error) { if (error.code === "ENOENT") return []; throw error; }
    return names.filter(name => /^[a-f0-9]{64}\.[1-9][0-9]*\.json$/.test(name)).map(name =>
      JSON.parse(readFileSync(path.join(this.folder(bindingKey), name), "utf8")));
  }
  matchingReceipt(bindingKey, receipt) {
    const records=[];
    for (const settled of [false,true]) {
      const folder=this.folder(bindingKey,settled);
      let names;
      try { names=readdirSync(folder); } catch(error) { if(error.code==='ENOENT') continue; throw error; }
      for (const name of names.filter(value=>/^[a-f0-9]{64}\.[1-9][0-9]*\.json$/.test(value))) {
        const record=JSON.parse(readFileSync(path.join(folder,name),'utf8'));
        if (record.endpointKey===bindingKey && record.outcome==='sent' && record.receipt===receipt
            && ['workspace_query_v2','workspace_text_v2'].includes(record.deliveryMode)) records.push(record);
      }
    }
    return records;
  }
  prior(record) {
    const prefix = `${digest(record.deliveryId)}.`;
    const records = [];
    for (const settled of [false, true]) {
      const folder = this.folder(record.endpointKey, settled);
      let names;
      try { names = readdirSync(folder); }
      catch (error) { if (error.code === "ENOENT") continue; throw error; }
      for (const name of names.filter(name => name.startsWith(prefix) && name.endsWith(".json"))) {
        records.push({ ...JSON.parse(readFileSync(path.join(folder, name), "utf8")), settled });
      }
    }
    return records;
  }
}

function syncDirectory(directory) {
  const fd = openSync(directory, "r");
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

function durableDirectory(directory) {
  const first = mkdirSync(directory, { recursive: true, mode: 0o700 });
  if (!first) return;
  // fsync the new directory entries too, including the first existing parent.
  const stop = path.dirname(first);
  for (let current = directory; ; current = path.dirname(current)) {
    syncDirectory(current);
    if (current === stop) break;
  }
}

export function workspaceQueryStateDirectory(api) {
  if (api.runtime?.state?.resolveStateDir) return path.join(api.runtime.state.resolveStateDir(), "agentbridge", "workspace-query-v2");
  const home = process.env.OPENCLAW_HOME?.trim() || os.homedir();
  const expand = value => path.resolve(value.startsWith("~") ? path.join(home, value.slice(1)) : value);
  const state = process.env.OPENCLAW_STATE_DIR?.trim();
  const config = process.env.OPENCLAW_CONFIG_PATH?.trim();
  return path.join(state ? expand(state) : config ? path.dirname(expand(config)) : path.join(home, ".openclaw"), "agentbridge", "workspace-query-v2");
}

export class WorkspaceQueryDelivery {
  constructor({ api, config, store = null, now = Date.now, saveMediaBuffer = null }) {
    this.api = api;
    this.config = config;
    this.store = store || new WorkspaceQueryReceiptStore(workspaceQueryStateDirectory(api));
    this.now = now;
    this.saveMediaBuffer = saveMediaBuffer;
    this.recoveryOffset = 0;
  }

  recognizesReceipt(binding, receipt) {
    try { return (this.store.matchingReceipt?.(binding.key,receipt) || []).length>0; }
    catch { return false; }
  }

  provesReceipt(binding, receipt, identityRouter) {
    const bot=telegramBotRouteRef(this.api.config,binding.accountId,binding.senderId);
    const scope=identityRouter.catalogCacheKeyForBinding?.(binding);
    if (!bot || !scope || !Number.isSafeInteger(receipt) || receipt<=0) return false;
    try {
      const records=this.store.matchingReceipt?.(binding.key,receipt) || [];
      return records.length===1 && records[0].botRouteRef===bot && records[0].credentialRef===digest(scope)
        && String(records[0].chatId)===String(binding.senderId) && sameTelegramAccount(records[0].accountId,binding.accountId);
    } catch { return false; }
  }

  async recover(binding, client, signal) {
    if (binding.channel !== "telegram") return;
    const pending = this.store.pending(binding.key);
    const start = this.recoveryOffset % Math.max(pending.length, 1);
    const batch = [...pending.slice(start), ...pending.slice(0, start)].slice(0, 16);
    this.recoveryOffset = start + batch.length;
    for (const record of batch) {
      const key = this.store.file(record);
      if (signal.aborted || active.has(key) || record.endpointKey !== binding.key) continue;
      // An old process might still be in its native send. It remains the owner;
      // a replacement process may settle its receipt only after it has exited.
      if (record.ownerPid !== process.pid && processAlive(record.ownerPid)) continue;
      active.add(key);
      try {
        if (!record.outcome) {
          record.outcome = record.state === "prepared" ? "unavailable" : "delivery_unknown";
          record.state = "completed";
          this.store.save(record);
        }
        await this.ack(record, client, signal);
      } catch {
        this.api.logger.warn("AgentBridge Workspace receipt settlement retained for recovery");
      } finally { active.delete(key); }
    }
  }

  async ack(record, client, signal) {
    const result = await client.callTool(deliveryTool(record), {
      ...controlArgs(record), action: "ack", outcome: record.outcome,
      ...(record.receipt ? { receipt: record.receipt } : {}),
      ...(record.outcome === "retry_after" ? { retry_after_seconds: record.retryAfterSeconds } : {}),
    }, { signal, meta: hostContextMeta() });
    if (result?.recorded === true) this.store.settle(record);
  }

  async deliver({ binding, client, endpoint, notification, signal, identityRouter, withDirectDelivery }) {
    const route = checkedRoute(binding, endpoint);
    if (!route || !validNotification(notification) || signal.aborted ||
        !identityRouter.restoreSessionBinding({ sessionKey: endpoint.conversationRef, bindingKey: binding.key })) return;
    const textOnly = notification.deliveryMode === "workspace_text_v2";
    const media = notification.deliveryMode === workspaceMediaMode;
    const record = { schema: "agentbridge.openclaw-workspace-query.v2", endpointKey: binding.key,
      deliveryId: notification.deliveryId, attemptCount: notification.attemptCount,
      pairingRef: notification.pairingRef, deliveryMode: notification.deliveryMode,
      ...(media ? { itemIndex: notification.itemIndex, itemCount: notification.itemCount } : textOnly ? { sourceEntryId: notification.sourceEntryId,
        partIndex: notification.partIndex, partCount: notification.partCount } : { sourceTaskId: notification.sourceTaskId }),
      ...(notification.deliveryMode === taskNotificationMode
        ? { sourceEventId: notification.sourceEventId, notificationKind: notification.notificationKind } : {}),
      endpointId: endpoint.endpointId, accountId: route.accountId, chatId: route.to,
      state: "prepared", ownerPid: process.pid, createdAt: new Date(this.now()).toISOString() };
    const key = this.store.file(record);
    const identityScope = identityRouter.catalogCacheKeyForBinding?.(binding);
    record.credentialRef = identityScope ? digest(identityScope) : null;
    record.botRouteRef = telegramBotRouteRef(this.api.config,route.accountId,route.to);
    const isCurrent = () => currentBinding(identityRouter, binding, endpoint, client) &&
      identityRouter.catalogCacheKeyForBinding?.(binding) === identityScope &&
      telegramBotRouteRef(this.api.config,route.accountId,route.to) === record.botRouteRef;
    if (active.has(key)) return;
    active.add(key);
    let mediaPayload;
    const startedAt = this.now();
    let issueMs = null, adapterMs = null, beginMs = null, sendMs = null, ackMs = null;
    try {
      const previous = this.store.read(record);
      if (previous) {
        // A terminal journal entry is a durable tombstone, even if Central
        // accidentally reclaims the same notification after an ACK was lost.
        if (previous.outcome && existsSync(this.store.file(previous))) await this.ack(previous, client, signal);
        return;
      }
      // A new lease attempt is not evidence that the previous native send
      // failed. Only an acknowledged, explicit rate-limit refusal permits it.
      if (this.store.prior(record).some(prior => prior.attemptCount >= record.attemptCount ||
          prior.outcome !== "retry_after" || !prior.settled || prior.pairingRef !== record.pairingRef)) return;
      const issueStarted = this.now();
      const issued = await client.callTool(deliveryTool(record), { ...controlArgs(record), action: "issue" }, { signal, meta: hostContextMeta() });
      issueMs = Math.max(0, this.now() - issueStarted);
      if (!issued?.available || signal.aborted) return;
      // Central freezes each text part and releases the next part only after
      // the previous native receipt. Never add a card, trim, split or rebuild
      // this text: a changed payload must not reuse its original delivery ID.
      if (textOnly && issued.resultView) return;
      const adapterStarted = this.now();
      const adapter = await this.api.runtime.channel.outbound.loadAdapter("telegram");
      adapterMs = Math.max(0, this.now() - adapterStarted);
      if (typeof adapter?.sendPayload !== "function") return;
      let payload;
      if (media) {
        if (issued.publicText || issued.resultView || issued.interaction || typeof this.saveMediaBuffer !== 'function') return;
        try {
          mediaPayload = await materializeWorkspaceMedia(issued.resource, { saveMediaBuffer: this.saveMediaBuffer,
            ordinal: record.itemIndex-1, partCount: record.itemCount, now: this.now() });
        } catch {
          // Local preparation cannot have reached Telegram. Settle this original
          // item explicitly; do not replace a failed image with any URL/group.
          record.state = "completed";
          record.outcome = "unavailable";
          if (this.store.reserve(record)) await this.ack(record, client, signal);
          return;
        }
        payload = mediaPayload.payload;
        record.resourceSha256 = mediaPayload.sha256;
        record.resourceByteSize = mediaPayload.byteSize;
      } else if (record.deliveryMode === taskNotificationMode) {
        payload = await taskNotificationPayload({ issued, record, adapter, allowedOrigins: this.config.allowedCardOrigins,
          runtimeConfig: this.api.config, route, now: this.now() });
      } else {
        const view = issued.resultView ? normalizeTrustedResultView(issued.resultView, {
          sourceTaskId: record.sourceTaskId, endpointId: record.endpointId,
          allowedOrigins: this.config.allowedCardOrigins, now: this.now(),
        }) : null;
        if (issued.resultView && !view) return;
        const text = typeof issued.publicText === "string" ? (textOnly ? issued.publicText : issued.publicText.trim()) : "";
        if (!text && !view) return;
        payload = { text: text || "OA 待办已查询，可从下方进入选择与办理。" };
        if (view) {
          if (typeof adapter.renderPresentation !== "function") return;
          const presentation = resultViewPresentation([view], "telegram", this.now());
          const publicCardText = [payload.text, presentation.title,
            ...presentation.blocks.filter(block => ["text", "context"].includes(block.type)).map(block => block.text)].join("\n\n");
          const rendered = await adapter.renderPresentation({ payload, presentation,
            ctx: { cfg: this.api.config, to: route.to, accountId: route.accountId, payload } });
          // The SDK's generic fallback includes button URLs in its plain text.
          // Keep signed links exclusively in native buttons, outside the text it
          // later caches as reply/model context.
          payload = rendered ? { ...rendered, text: publicCardText } : null;
        }
      }
      // Freeze one compact text+buttons payload. Escape all text ourselves so
      // Markdown expansion, rich-message fallback and internal chunking cannot
      // turn this first-batch delivery into multiple platform sends.
      if (!payload || typeof payload.text !== "string" || (!media && payload.mediaUrl) || payload.mediaUrls?.length) return;
      payload = { ...payload, text: escapeHtml(payload.text) };
      if (!payload.text || payload.text.length > 3500 || signal.aborted ||
          !(Date.parse(issued.leaseExpiresAt) > this.now()) || !isCurrent()) return;
      record.payloadHash = digest(JSON.stringify(payload));
      if (!this.store.reserve(record)) return;
      // Persist before asking for the permit. A lost begin reply, crash, abort,
      // or failed local write after it can never cause a second native send.
      record.state = "begin_requested";
      this.store.save(record);
      let began;
      const beginStarted = this.now();
      try { began = await client.callTool(deliveryTool(record), { ...controlArgs(record), action: "begin" }, { signal, meta: hostContextMeta() }); }
      catch { return; }
      beginMs = Math.max(0, this.now() - beginStarted);
      if (began?.allowed !== true || signal.aborted || !isCurrent()) {
        record.outcome = began?.allowed === false ? "unavailable" : "delivery_unknown";
      } else {
        const persistReceipt = async result => {
          const receipt = checkedReceipt(result, route);
          if (!receipt || (record.receipt && record.receipt !== receipt)) throw new Error("WORKSPACE_QUERY_RECEIPT_INVALID");
          record.receipt = receipt;
          record.state = "completed";
          record.outcome = "sent";
          this.store.save(record);
        };
        const sendStarted = this.now();
        try {
          const result = await withDirectDelivery(() => adapter.sendPayload({
            cfg: singleAttemptConfig(this.api.config), to: route.to, accountId: route.accountId,
            text: payload.text, payload, formatting: { parseMode: "HTML" }, onDeliveryResult: persistReceipt,
            ...(media ? { forceDocument: true, mediaReadFile: mediaPayload.mediaReadFile,
              mediaLocalRoots: mediaPayload.mediaLocalRoots } : {}),
          }));
          if (!record.receipt) await persistReceipt(result);
        } catch (error) {
          // A callback receipt outranks a subsequent SDK bookkeeping failure.
          if (!record.receipt) Object.assign(record, sendFailure(error));
        } finally {
          sendMs = Math.max(0, this.now() - sendStarted);
        }
      }
      record.state = "completed";
      this.store.save(record);
      const ackStarted = this.now();
      await this.ack(record, client, signal);
      ackMs = Math.max(0, this.now() - ackStarted);
      if (record.outcome === "sent" && began?.allowed && began.closedCards) {
        try {
          await closeReceiptedCards(this.store, record, began.closedCards, payload.text, this.api.config,
            () => !signal.aborted && isCurrent() && this.now() < Date.parse(issued.leaseExpiresAt));
        } catch {
          this.api.logger?.warn?.("AgentBridge Telegram card update unavailable after confirmed result delivery");
        }
      }
    } finally {
      const totalMs = Math.max(0, this.now() - startedAt);
      if (totalMs >= 2500) {
        this.api.logger?.warn?.(
          `AgentBridge Workspace delivery slow (mode=${record.deliveryMode}, outcome=${record.outcome || "none"}, totalMs=${totalMs}, issueMs=${issueMs}, adapterMs=${adapterMs}, beginMs=${beginMs}, sendMs=${sendMs}, ackMs=${ackMs})`,
        );
      }
      if (mediaPayload?.localPath) await unlink(mediaPayload.localPath).catch(() => {});
      active.delete(key);
    }
  }
}

function controlArgs(record) {
  return { agent_host: "openclaw", endpoint_key: record.endpointKey, pairing_ref: record.pairingRef,
    delivery_id: record.deliveryId, attempt_count: record.attemptCount };
}
function validNotification(value) {
  const source = value?.deliveryMode === workspaceMediaMode ? Number.isSafeInteger(value.itemIndex) && Number.isSafeInteger(value.itemCount) &&
      value.itemIndex>0 && value.itemIndex<=value.itemCount && value.itemCount<=4
    : value?.deliveryMode === taskNotificationMode ? validTaskNotification(value)
    : value?.deliveryMode === "workspace_query_v2"
    ? typeof value.sourceTaskId === "string" && value.sourceTaskId.length > 0
    : value?.deliveryMode === "workspace_text_v2" && typeof value.sourceEntryId === "string" && value.sourceEntryId.length > 0 &&
      Number.isSafeInteger(value.partIndex) && Number.isSafeInteger(value.partCount) &&
      value.partIndex > 0 && value.partIndex <= value.partCount;
  return source && /^[a-f0-9-]{36}$/.test(value.deliveryId || "") &&
    /^[a-f0-9]{64}$/.test(value.pairingRef || "") && Number.isSafeInteger(value.attemptCount) && value.attemptCount > 0 &&
    ["workspace_query_v2", "workspace_text_v2", taskNotificationMode, workspaceMediaMode].includes(value.deliveryMode);
}
function checkedRoute(binding, endpoint) {
  const peer = /^agent:[^:]+:telegram:(?:direct|dm):([1-9][0-9]*)$/iu.exec(endpoint?.conversationRef || "")?.[1];
  const route = endpoint?.route;
  if (!peer || peer !== binding.senderId || binding.channel !== "telegram" || !endpoint.endpointId ||
      endpoint.clientType !== "telegram" || endpoint.externalSubject !== peer || route?.channel !== "telegram" ||
      String(route.to).replace(/^telegram:/u, "") !== peer || ![null, undefined, ""].includes(route.threadId) ||
      !sameTelegramAccount(route.accountId, binding.accountId) || !sameTelegramAccount(endpoint.accountId, binding.accountId)) return null;
  return { to: peer, accountId: canonicalTelegramAccount(binding.accountId) };
}
function currentBinding(router, binding, endpoint, client) {
  if (!checkedRoute(binding, endpoint)) return false;
  if (typeof router.resolvePinnedSession !== "function") return false;
  const current = router.resolvePinnedSession({ sessionKey: endpoint.conversationRef });
  return current?.bound && current.binding?.key === binding.key &&
    current.client === client && current.binding.senderId === binding.senderId && sameTelegramAccount(current.binding.accountId, binding.accountId);
}
export function checkedReceipt(result, route) {
  const id = typeof result?.messageId === "string" && /^[1-9][0-9]*$/.test(result.messageId) ? Number(result.messageId) : result?.messageId;
  if (!Number.isSafeInteger(id) || id <= 0 || String(result?.chatId) !== route.to ||
      (result.channel !== undefined && result.channel !== "telegram") ||
      (result.accountId !== undefined && !sameTelegramAccount(result.accountId, route.accountId))) return null;
  return id;
}
export function singleAttemptConfig(config) {
  const telegram = config?.channels?.telegram || {};
  // The Telegram transport has a second IPv4/IP fallback loop below retry.
  // An explicit non-ipv4first DNS order disables that loop in the supported
  // SDK; retain the existing proxy/account while pinning one transport attempt.
  const single = value => ({ ...value, retry: { ...value?.retry, attempts: 1 }, richMessages: false,
    network: { ...value?.network, dnsResultOrder: "verbatim" } });
  return { ...config, channels: { ...config?.channels, telegram: { ...single(telegram),
    ...(telegram.accounts ? { accounts: Object.fromEntries(Object.entries(telegram.accounts).map(([id, value]) => [id, single(value)])) } : {}),
  } } };
}
export function sendFailure(error) {
  // Only structured Telegram API refusals prove the request was not accepted.
  // Wrapper messages, transport failures and missing/mismatched receipts do not.
  const response = error?.error_code ? error : error?.error?.error_code ? error.error : null;
  if (response?.error_code === 429 && Number.isSafeInteger(response.parameters?.retry_after) && response.parameters.retry_after > 0) {
    return { outcome: "retry_after", retryAfterSeconds: response.parameters.retry_after };
  }
  if ([400, 401, 403, 404].includes(response?.error_code)) return { outcome: "rejected" };
  return { outcome: "delivery_unknown" };
}
function processAlive(pid) {
  if (!Number.isSafeInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (error) { return error.code === "EPERM"; }
}
function escapeHtml(text) { return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }

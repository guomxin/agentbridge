import { createHash } from 'node:crypto';
import { compactCompletedEntries, openProjectionLocalStore } from './timeline-storage.js';
import { checkedReceipt, sendFailure, singleAttemptConfig } from './workspace-query-delivery.js';
import { sendSharedFiles } from './telegram-shared-files.js';
import { canonicalTelegramAccount, sameTelegramAccount, telegramBotRouteRef } from './telegram-identity.js';
import { hostContextMeta, HOST_CONTEXT_META_KEY } from './host-contract.js';
import { directDmDeliveryInstruction, finalReadText, messageToolAttempted, readDeliveryInstruction, unavailableRead } from './telegram-skill-reply.js';
import { exactCatalog, selectionRequest, originalWorkLogDraft, unverifiedScopedReadStop, privateDmDeliveryPlan, skillBindingOutcomeForRun } from './business-skills.js';
import { publicTimelineText } from './timeline-projection.js';
import { pendingDispatch, pendingMessage, pendingReply, plainDispatch, plainMessage } from './telegram-pending.js';
import { unavailable as workLogUnavailable, workLogMessage, workLogReply } from './telegram-work-log.js';
import { dailyUnavailable, dailyWorkMessage, dailyWorkReply } from './telegram-daily-work.js';

const hash = value => createHash('sha256').update(value).digest('hex');
const positive = value => /^[1-9][0-9]*$/.test(String(value)) && Number.isSafeInteger(Number(value));
const peer = value => String(value ?? '').replace(/^telegram:/, '');
const handled = Object.freeze({ handled: true, reason: 'agentbridge.read-only-reference' });

// The native route accepts Telegram HTML. Generate only balanced, line-local
// emphasis from escaped text. Keep literal code, ambiguous delimiters and
// incomplete spans intact. The receipt continues to bind the original answer.
function telegramText(escaped) {
  if (/[`\\]|\*{3}/.test(escaped)) return escaped;
  const lines = escaped.split('\n').map(line => {
    const parts = line.split('**');
    if (parts.length % 2 === 0 || parts.some((v, i) => i % 2 && (!v.trim() || v.includes('*')))) return line;
    return parts.map((value, i) => i % 2 ? '<b>' + value + '</b>' : value).join('');
  });
  const formatted = lines.join('\n');
  return formatted.length <= 3500 ? formatted : escaped;
}

// A model message(send) call is not a reply capability: it may carry an arbitrary
// target and body. This public reply_dispatch handler owns only a received
// private Telegram message and sends its checked public summary or skill denial. The SDK
// gets no reply payload, so its normal dispatcher cannot send it a second time.
export class TelegramReferenceReply {
  constructor({ api, router, coordinator, reference, sharedState, store, diagnosticsStore, loadSessionSdk, now = Date.now }) {
    this.api = api; this.router = router; this.coordinator = coordinator; this.reference = reference; this.now = now;
    this.store = store === undefined ? openProjectionLocalStore(api, 'telegram-reference-replies-v1') : store;
    this.diagnosticsStore = diagnosticsStore === undefined
      ? (store === undefined ? openProjectionLocalStore(api, 'telegram-turn-diagnostics-v1') : null)
      : diagnosticsStore;
    this.readTurns = sharedState.telegramReadTurns ||= new Map();
    this.loadSessionSdk = loadSessionSdk || (() => import('openclaw/plugin-sdk/session-store-runtime'));
    this.sources = sharedState.telegramReferenceSources ||= new Map();
  }
  diagnosticKey(source) { return 'diag:' + hash(JSON.stringify([source.sessionKey, source.botRouteRef, source.sourceId])); }
  recordDiagnostic(source, fields) {
    if (!this.diagnosticsStore || !source) return;
    try {
      const key = this.diagnosticKey(source);
      const now = this.now();
      this.diagnosticsStore.update(key, prev => {
        const lastConfirmedStage = fields.lastConfirmedStage ?? prev?.lastConfirmedStage ?? 'intake';
        const failureStage = Object.hasOwn(fields, 'failureStage') ? fields.failureStage : (prev?.failureStage ?? null);
        const terminalState = fields.terminalState ?? prev?.terminalState ?? 'active';
        const deliveryState = fields.deliveryState ?? prev?.deliveryState ?? 'pending';
        const deliveryReceipt = Object.hasOwn(fields, 'deliveryReceipt') ? fields.deliveryReceipt : (prev?.deliveryReceipt ?? null);
        const runId = fields.runId ?? prev?.runId ?? null;
        const taskId = fields.taskId ?? prev?.taskId ?? null;
        const lifecycleState = deliveryState === 'sent' && positive(deliveryReceipt)
          ? 'confirmed'
          : deliveryState === 'delivery_unknown'
            ? 'delivery_unknown'
            : deliveryState === 'sending' || lastConfirmedStage === 'delivery_sending'
              ? 'sent'
              : deliveryState === 'suppressed_native_card'
                ? 'confirmed'
                : deliveryState === 'suppressed_external_attempt'
                  ? 'sent'
                  : lastConfirmedStage === 'agent_end' && terminalState === 'completed'
                    ? 'answer_generated'
                    : taskId
                      ? 'tool_executed'
                      : !runId
                        ? 'unadmitted'
                        : terminalState === 'error'
                          ? 'failed'
                          : 'admitted';
        return {
          schema: 'agentbridge.openclaw-dm-diagnostic.v1',
          sourceIdSha256: hash(String(source.sourceId)),
          sessionKeySha256: hash(String(source.sessionKey)),
          botRouteRef: source.botRouteRef,
          runId,
          taskId,
          deliveryOwner: fields.deliveryOwner ?? prev?.deliveryOwner ?? null,
          lifecycleState,
          lastConfirmedStage,
          failureStage,
          failureCategory: Object.hasOwn(fields, 'failureCategory') ? fields.failureCategory : (prev?.failureCategory ?? null),
          terminalState,
          deliveryState,
          deliveryReceipt,
          recoveryAllowed: fields.recoveryAllowed ?? prev?.recoveryAllowed ?? 'none',
          updatedAt: now,
          ...(fields.completedAt ? { completedAt: fields.completedAt } : prev?.completedAt ? { completedAt: prev.completedAt } : {}),
        };
      });
    } catch { /* Diagnostics never alter delivery or replay decisions. */ }
  }
  diagnostic(sessionKey, sourceId) {
    const source = this.sources.get(this.sourceKey(sessionKey, sourceId));
    if (!source || !this.diagnosticsStore) return null;
    return this.diagnosticsStore.lookup(this.diagnosticKey(source)) ?? null;
  }
  scope(sessionKey) {
    const to = /^agent:[^:]+:telegram:(?:direct|dm):([1-9][0-9]*)$/.exec(sessionKey || '')?.[1];
    const identity = this.reference.identity(sessionKey), route = this.coordinator.sessionRoutes.get(sessionKey);
    const fingerprint = this.reference.fingerprint(identity, sessionKey);
    const accountId = canonicalTelegramAccount(identity?.binding?.accountId);
    const botRouteRef = telegramBotRouteRef(this.api.config, accountId, to);
    if (!to || !identity?.bound || identity.binding.channel !== 'telegram' || peer(identity.binding.senderId) !== to ||
        !fingerprint || !botRouteRef || route?.channel !== 'telegram' || peer(route.to) !== to ||
        !sameTelegramAccount(route.accountId, accountId) || ![undefined, null, ''].includes(route.threadId)) return null;
    return { sessionKey, endpointKey: this.router.endpointKeyForSession(sessionKey), route: { to, accountId },
      identityRef: hash(fingerprint), botRouteRef, hostInstanceId: hostContextMeta()[HOST_CONTEXT_META_KEY].hostInstanceId };
  }
  current(record) {
    const scope = this.scope(record.sessionKey);
    return scope && ['endpointKey', 'identityRef', 'botRouteRef', 'hostInstanceId'].every(key => scope[key] === record[key]);
  }
  capture(event, context) {
    const sessionKey = event.sessionKey || context.sessionKey;
    this.readTurns.delete(sessionKey);
    const sourceKey = this.sourceKey(sessionKey, event.messageId);
    this.sources.delete(sourceKey);
    const text = event.content ?? event.text;
    const selection = this.reference.select(text, { sessionKey });
    const exclusive = !selection && Boolean(selectionRequest(text));
    const pending = !selection && !exclusive && pendingMessage(text, event, context);
    const workLog = !selection && !exclusive && workLogMessage(text) && plainMessage(event, context);
    const dailyWork = !selection && !exclusive && dailyWorkMessage(text) && plainMessage(event, context);
    const candidate = !selection && !pending && !workLog && !dailyWork && plainMessage(event, context) &&
      typeof text === 'string' && text.trim().length > 0 && text.length <= 20000 && !/^[!/]/u.test(text.trim());
    if (!selection && !exclusive && !pending && !workLog && !dailyWork && !candidate) return;
    const scope = this.scope(sessionKey), sourceId = event.messageId, turn = this.reference.turn(sessionKey);
    if (!scope || !turn || !positive(sourceId) || typeof text !== 'string' || !text.isWellFormed() ||
        context.channelId !== 'telegram' || peer(event.senderId) !== scope.route.to || peer(event.from) !== scope.route.to ||
        peer(context.conversationId) !== scope.route.to || !sameTelegramAccount(context.accountId, scope.route.accountId) ||
        [event.channelId, event.metadata?.provider, event.metadata?.originatingChannel].some(value => value != null && value !== 'telegram') ||
        [event.conversationId, context.senderId, event.metadata?.senderId, event.metadata?.originatingTo, event.metadata?.to]
          .some(value => value != null && peer(value) !== scope.route.to) ||
        !sameTelegramAccount(event.accountId ?? context.accountId, scope.route.accountId) ||
        context.sessionKey && context.sessionKey !== sessionKey ||
        [event.threadId, context.threadId, event.metadata?.threadId].some(value => value != null && value !== '') ||
        event.isGroup === true || context.isGroup === true || event.metadata?.isGroup === true ||
        context.messageId != null && String(context.messageId) !== String(sourceId)) return;
    this.sources.set(sourceKey, { ...scope, sourceId: String(sourceId), turn, selection: structuredClone(selection), ...(exclusive ? { exclusive: true } : {}),
      ...(dailyWork ? { dailyWork: true } : {}), ...(candidate ? { candidate: true } : {}), ...(pending ? { pending: true } : {}),
      ...(workLog ? { workLog: true } : {}), sourceTextSha256: hash(text.trim()) });
    // Only volatile received-event snapshots, never persisted sends, are bounded.
    if (this.sources.size > 500) this.sources.delete(this.sources.keys().next().value);
  }
  sourceKey(sessionKey, sourceId) { return JSON.stringify([sessionKey, String(sourceId)]); }
  forget(sessionKey) {
    this.readTurns.delete(sessionKey);
    for (const [key, value] of this.sources) if (value.sessionKey === sessionKey) this.sources.delete(key);
  }
  validTurn(source, context, text) {
    return source && this.current(source) && !context.signal?.aborted &&
      this.sources.get(this.sourceKey(source.sessionKey, source.sourceId)) === source && source.sourceTextSha256 === hash(text.trim()) &&
      context.trigger === 'user' && context.channel === 'telegram' &&
      peer(context.senderId) === source.route.to && peer(context.chatId) === source.route.to &&
      peer(context.channelId) === source.route.to &&
      (!context.messageProvider || context.messageProvider === 'telegram') &&
      (!context.channelContext?.sender?.id || peer(context.channelContext.sender.id) === source.route.to) &&
      (!context.channelContext?.chat?.id || peer(context.channelContext.chat.id) === source.route.to) &&
      (!context.channelContext?.chat?.type || ['direct', 'private', 'dm'].includes(context.channelContext.chat.type));
  }
  canSend(sdk, context) {
    const agentId = context.sessionKey.split(':')[1];
    const storePath = sdk.resolveStorePath(this.api.config.session?.store, { agentId });
    const entry = sdk.getSessionEntry({ agentId, sessionKey: context.sessionKey, storePath, readConsistency: 'latest' });
    // Respect the original SDK session's /send policy, including a denial that
    // arrives while Central is resolving. A reset changes this snapshot; a new
    // session is allowed only by the original dispatcher and current SDK policy.
    return Boolean((entry?.sessionId ?? null) === context.sessionId && !entry?.spawnedBy && !entry?.parentSessionKey &&
      sdk.resolveSendPolicy({ cfg: this.api.config, entry, sessionKey: context.sessionKey, channel: 'telegram', chatType: 'direct' }) === 'allow');
  }
  // Pin the SDK session before Central handles the turn. Shared replies must
  // never enter the private reference store, transcript or timeline.
  async sharedSender(event, context, { sessionKey, sourceId, routeRef, endpointKey }) {
    const input = event.ctx, source = this.scope(sessionKey);
    if (!source || source.botRouteRef !== routeRef || source.endpointKey !== endpointKey ||
        event.isTailDispatch || event.sendPolicy !== 'allow' || context.abortSignal?.aborted ||
        (event.suppressUserDelivery && event.sourceReplyDeliveryMode !== 'message_tool_only') ||
        input.ParentSessionKey || input.ModelParentSessionKey || input.ChatType !== 'direct' ||
        input.SessionKey !== sessionKey || peer(input.From) !== source.route.to ||
        !sameTelegramAccount(input.AccountId, source.route.accountId) || !positive(sourceId) ||
        [input.MessageThreadId, event.originatingThreadId].some(value => value != null && value !== '') ||
        (event.shouldRouteToOriginating && (event.originatingChannel !== 'telegram' ||
          peer(event.originatingTo) !== source.route.to ||
          !sameTelegramAccount(event.originatingAccountId, source.route.accountId)))) return null;
    const sdk = await this.loadSessionSdk();
    const agentId = sessionKey.split(':')[1];
    const storePath = sdk.resolveStorePath(this.api.config.session?.store, { agentId });
    const entry = sdk.getSessionEntry({ sessionKey, agentId, storePath, readConsistency: 'latest' });
    const pinned = { sessionKey, sessionId: entry?.sessionId ?? null };
    const current = () => !context.abortSignal?.aborted && this.current(source) && this.canSend(sdk, pinned) &&
      telegramBotRouteRef(this.api.runtime?.config?.current?.() || this.api.config,
        source.route.accountId, source.route.to) === source.botRouteRef;
    if (!current()) return null;
    let used = false;
    return async (answer, active, onConfirmed, onRejected, files, parts, revalidate) => {
      if (used || !answer || !current() || !active()) return false;
      used = true;
      const adapter = await this.api.runtime.channel.outbound.loadAdapter('telegram');
      if (!adapter?.sendPayload || !current() || !active()) return false;
      let navigation = false;
      if (!parts) {
        const escaped = answer.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
        navigation = escaped.length > 3500;
        parts = [navigation ? '回复较长，请在网页端的原共享会话中查看完整内容。' : escaped];
      }
      const ids = [];
      for (const part of parts) {
        if (ids.length && (!current() || !active() || !await revalidate?.())) return false;
        if (!current() || !active()) return false;
        const text = telegramText(part);
        let receipt, invalid = false;
        const capture = result => {
          const id = checkedReceipt(result, source.route);
          if (!id || id <= (ids.at(-1) ?? Number(sourceId)) || receipt && receipt !== id) invalid = true;
          else receipt = id;
        };
        try {
          const result = await this.coordinator.withNativeDirectDelivery(sessionKey, () => adapter.sendPayload({
            cfg: singleAttemptConfig(this.api.config), ...source.route, replyToId: sourceId,
            text, payload: { text }, formatting: { parseMode: 'HTML' }, onDeliveryResult: capture,
          }));
          if (!receipt || result?.messageId != null) capture(result);
        } catch (error) {
          // Missing receipts never permit replay. Only a structured refusal
          // proves failure before the first part.
          if (!receipt && !ids.length && current() && active() &&
              ["rejected", "retry_after"].includes(sendFailure(error).outcome)) {
            await onRejected([]).catch(() => {});
          }
        }
        if (invalid || !receipt) return false;
        ids.push(receipt);
        if (ids.length < parts.length && current() && active()) {
          await onRejected([...ids]).catch(() => {}); // Diagnostic only.
        }
      }
      if (navigation) return true;
      // A lost ACK may replay only the exact receipt, never the Telegram send.
      for (let attempt = 0; attempt < 2 && current() && active(); attempt++) {
        try {
          const result = await onConfirmed(ids);
          if (result?.allowed !== true) {
            this.api.logger.warn("AgentBridge shared presentation declined");
            return true;
          }
          if (files) {
            await sendSharedFiles({files, source, sourceId, textReceipt:ids.at(-1), current:() => current() && active(),
              adapter, coordinator:this.coordinator, api:this.api}).catch(() => {});
          }
          break;
        } catch {
          if (attempt === 1) this.api.logger.warn("AgentBridge shared presentation unconfirmed");
        }
      }
      return true;
    };
  }
  fallback(event, context) {
    if (!/^agent:[^:]+:telegram:(?:direct|dm):[1-9][0-9]*$/.test(context.sessionKey || '') ||
        !this.reference.select(event.cleanedBody, context)) return undefined;
    this.reference.lock(context);
    return handled; // No authoritative original MessageSid: never guess a send.
  }
  async dispatch(event, context) {
    const input = event.ctx || {}, sessionKey = event.sessionKey || input.SessionKey;
    const sourceId = input.MessageSidFull ?? input.MessageSid ?? input.MessageSidFirst ?? input.MessageSidLast;
    const text = input.BodyForCommands || input.RawBody || input.Body;
    const source = this.sources.get(this.sourceKey(sessionKey, sourceId));
    const privateRead = (source?.candidate || source?.workLog) && event.sourceReplyDeliveryMode === 'message_tool_only' &&
      !event.isTailDispatch && event.sendPolicy === 'allow' && !event.inboundAudio && !event.images?.length &&
      input.InboundEventKind !== 'room_event' && !input.ExplicitDeliverRoute && input.CommandSource !== 'native' &&
      plainDispatch(input, sourceId, text) &&
      typeof text === 'string' && hash(text.trim()) === source.sourceTextSha256;
    const referenceContext = { sessionKey, runId: event.runId, referenceTurn: source?.turn };
    if (!/^agent:[^:]+:telegram:(?:direct|dm):[1-9][0-9]*$/.test(sessionKey || '') || typeof text !== 'string' ||
        !(privateRead || source?.pending || source?.dailyWork || source?.workLog || source?.exclusive || source?.selection || this.reference.select(text, referenceContext))) return undefined;
    if (source?.dailyWork && (event.inboundAudio || event.images?.length || input.InboundEventKind === 'room_event' ||
        input.ExplicitDeliverRoute || input.CommandSource === 'native' || !dailyWorkMessage(text) ||
        !plainDispatch(input, sourceId, text) || hash(text.trim()) !== source.sourceTextSha256)) return undefined;
    if (source?.pending && (!pendingDispatch(input, sourceId, text) || hash(text.trim()) !== source.sourceTextSha256)) return undefined;
    if (source?.workLog && (!plainDispatch(input, sourceId, text) || hash(text.trim()) !== source.sourceTextSha256)) return undefined;
    if (source?.selection || !source) this.reference.lock(referenceContext);
    // message_tool_only suppresses automatic replies, not this authenticated
    // original-session transport. Parent-owned/background sessions stay barred.
    if (!event.isTailDispatch && event.sendPolicy === 'allow' &&
        (!event.suppressUserDelivery || event.sourceReplyDeliveryMode === 'message_tool_only') &&
        !input.ParentSessionKey && !input.ModelParentSessionKey &&
        input.ChatType === 'direct' && input.SessionKey === sessionKey &&
        peer(input.From) === source?.route.to && sameTelegramAccount(input.AccountId, source?.route.accountId) &&
        [input.MessageThreadId, event.originatingThreadId].every(value => value == null || value === '') &&
        (!event.shouldRouteToOriginating || event.originatingChannel === 'telegram' &&
          peer(event.originatingTo) === source?.route.to && sameTelegramAccount(event.originatingAccountId, source?.route.accountId))) {
      const original = { ...referenceContext, sourceId: String(sourceId), signal: context.abortSignal,
        trigger: 'user', channel: input.OriginatingChannel ?? input.Surface ?? input.Provider,
        messageProvider: input.Provider, chatId: peer(input.ChatId ?? input.To), channelId: peer(input.OriginatingTo ?? input.To),
        senderId: input.SenderId, channelContext: input.ChannelContext };
      if (privateRead && !source.workLog && this.validTurn(source, original, text) && this.reference.turn(sessionKey) === source.turn) {
        const key = this.receiptKey(source);
        const existingReceipt = this.store?.lookup(key);
        if (existingReceipt || this.readTurns.get(sessionKey)?.source === source && this.readTurns.get(sessionKey).runId) {
          const confirmed = Boolean(existingReceipt?.state === 'sent' && positive(existingReceipt.receipt));
          return {handled:true, queuedFinal:confirmed, counts:{tool:0,block:0,final:confirmed?1:0}};
        }
        // Let the host run its own authorized resolver exactly once. Starting
        // a second resolver here queues a follow-up behind this same turn.
        this.readTurns.set(sessionKey, {source, original});
        if (this.readTurns.size > 500) this.readTurns.delete(this.readTurns.keys().next().value);
        if (!source.exclusive) return undefined;
      } else if (privateRead && !source.workLog && !source.exclusive) return undefined;
      const result = await this.reply({ cleanedBody: text }, original);
      if (!result) {
        // Resolve an existing card first. Only the fall-through to an
        // ordinary/new plan may produce a centrally verified no-effect reply.
        if (privateRead && source.workLog && this.validTurn(source, original, text) &&
            this.reference.turn(sessionKey) === source.turn) {
          this.readTurns.set(sessionKey, {source, original});
          if (this.readTurns.size > 500) this.readTurns.delete(this.readTurns.keys().next().value);
        }
        return undefined;
      }
    }
    let confirmed = false;
    try {
      const record = source && this.store?.lookup(this.receiptKey(source));
      confirmed = Boolean(record?.state === 'sent' && positive(record.receipt) && this.current(record) &&
        record.sourceTextSha256 === hash(text.trim()));
    } catch {} // A failed receipt read cannot invent a delivered final reply.
    const replyKind = source?.dailyWork ? 'agentbridge_daily_work' : source?.workLog ? 'agentbridge_work_log_recovery' :
      source?.pending ? 'agentbridge_pending_query' : source?.exclusive ? 'agentbridge_skill_stop' : 'agentbridge_reference';
    context.recordProcessed?.('completed', { reason: replyKind + (confirmed ? '_sent' : '_unconfirmed') });
    context.markIdle?.('message_completed');
    return { handled: true, queuedFinal: confirmed, counts: { tool: 0, block: 0, final: confirmed ? 1 : 0 } };
  }
  bindRead(context, text) {
    const {sessionKey, runId} = context;
    const turn = this.readTurns.get(sessionKey);
    if (!turn || !runId || !context.sessionId || !text || !this.store || turn.runId && turn.runId !== runId ||
        !this.validTurn(turn.source, turn.original, text) || this.reference.turn(sessionKey) !== turn.source.turn ||
        this.coordinator.skillTrialForSession(sessionKey) || this.reference.blocked(turn.original)) return;
    const baseState = {
      runId,
      sessionId: context.sessionId,
      blockedMessageCallIds: turn.blockedMessageCallIds instanceof Set ? turn.blockedMessageCallIds : new Set(),
      messageAttempted: Boolean(turn.messageAttempted),
      messageSent: Boolean(turn.messageSent),
      externalReceipt: turn.externalReceipt ?? null,
      nativeArtifactDelivered: Boolean(turn.nativeArtifactDelivered),
      taskId: turn.taskId ?? null,
    };
    if (turn.source.workLog) {
      Object.assign(turn, baseState, { owner: 'work_log_projection', projectionOnly: true });
      this.recordDiagnostic(turn.source, { runId, deliveryOwner: 'work_log_projection', lastConfirmedStage: 'bound' });
      return undefined;
    }
    const plan = privateDmDeliveryPlan(this.router, context, this.reference.identity(sessionKey), text);
    if (plan?.owner === 'host_preload_read') {
      Object.assign(turn, baseState, { owner: 'host_preload_read', projectionOnly: false });
      this.recordDiagnostic(turn.source, { runId, deliveryOwner: 'host_preload_read', lastConfirmedStage: 'bound' });
      return readDeliveryInstruction;
    }
    if (plan?.owner === 'host_preload_stop') {
      Object.assign(turn, baseState, { owner: 'host_preload_stop', stopText: plan.stopText, projectionOnly: false });
      this.recordDiagnostic(turn.source, { runId, deliveryOwner: 'host_preload_stop', lastConfirmedStage: 'preload_stop' });
      return readDeliveryInstruction;
    }
    if (plan?.owner === 'host_direct_dm') {
      Object.assign(turn, baseState, { owner: 'host_direct_dm', routeKind: plan.routeKind, projectionOnly: false });
      this.recordDiagnostic(turn.source, { runId, deliveryOwner: 'host_direct_dm', lastConfirmedStage: 'bound' });
      return directDmDeliveryInstruction;
    }
    // Unverified/fallback route: keep only authenticated work-log projections, never arbitrary model text.
    Object.assign(turn, baseState, { owner: 'work_log_projection', projectionOnly: true });
    this.recordDiagnostic(turn.source, { runId, deliveryOwner: 'work_log_projection', lastConfirmedStage: 'bound' });
    return undefined;
  }
  guardMessageTool(context, toolName, toolCallId = null) {
    if (!['message', 'openclawmessage'].includes(toolName)) return null;
    const sessionKey = context?.sessionKey;
    const turn = sessionKey && this.readTurns.get(sessionKey);
    if (!turn?.runId || (context.runId && turn.runId !== context.runId)) return null;
    if (['host_preload_read', 'host_preload_stop', 'host_direct_dm'].includes(turn.owner)) {
      if (typeof toolCallId === 'string' && toolCallId) turn.blockedMessageCallIds?.add(toolCallId);
      return {
        block: true,
        blockReason: '当前私聊由宿主核对原私聊并投递本轮最终正文，不得调用 message 工具。请直接输出普通最终正文。',
      };
    }
    turn.messageAttempted = true;
    return null;
  }
  noteExternalMessage(sessionKey, { runId = null, replyToId = null, sent = false, receipt = null } = {}) {
    const turn = sessionKey && this.readTurns.get(sessionKey);
    if (!turn) return;
    if (runId && turn.runId && runId !== turn.runId) return;
    if (replyToId != null && String(replyToId) !== String(turn.source.sourceId)) return;
    if (sent) {
      if (positive(receipt) && this.store?.entries().some(row =>
          row.value?.botRouteRef === turn.source.botRouteRef && row.value?.receipt === Number(receipt) &&
          String(row.value?.sourceId) !== String(turn.source.sourceId))) {
        return; // Late receipt belonging to a previously recorded turn.
      }
      if (turn.runId && !runId && replyToId == null && !turn.messageAttempted &&
          ['host_preload_read', 'host_preload_stop', 'host_direct_dm'].includes(turn.owner)) {
        return; // Unattributed late send receipt with no send attempt in this turn.
      }
      turn.messageAttempted = true;
      turn.messageSent = true;
      if (positive(receipt)) turn.externalReceipt = Number(receipt);
      return;
    }
    turn.messageAttempted = true;
  }
  noteNativeDelivery(sessionKey, { taskId = null } = {}) {
    const turn = sessionKey && this.readTurns.get(sessionKey);
    if (!turn) return;
    turn.nativeArtifactDelivered = true;
    if (typeof taskId === 'string' && taskId) turn.taskId = taskId;
  }
  async finishRead(event, context) {
    const {sessionKey, runId} = context;
    const turn = this.readTurns.get(sessionKey);
    if (!turn?.runId || turn.runId !== runId || event.runId && event.runId !== runId) return;
    this.readTurns.delete(sessionKey);
    // Capture synchronous run-scoped bindings before plugin.js calls releaseSkillRun.
    const identity = this.reference.identity(sessionKey);
    const draft = originalWorkLogDraft(this.router, sessionKey, runId);
    const skillInfo = skillBindingOutcomeForRun(this.router, context, identity);
    const taskId = turn.taskId || this.coordinator.activeOriginTaskForSession(sessionKey) || null;
    const text = this.coordinator.currentUserMessageForSession(sessionKey);
    const current = () => text && this.reference.turn(sessionKey) === turn.source.turn &&
      !this.coordinator.skillTrialForSession(sessionKey) && !this.reference.blocked(turn.original) &&
      this.validTurn(turn.source, turn.original, text);
    if (!current() || turn.sessionId && context.sessionId && turn.sessionId !== context.sessionId) {
      this.recordDiagnostic(turn.source, {
        runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
        failureStage: 'scope_recheck', failureCategory: 'binding_or_permission',
        terminalState: event.success === true ? 'completed' : 'error',
        deliveryState: 'suppressed_scope_changed', recoveryAllowed: 'none', completedAt: this.now(),
      });
      return;
    }
    if (turn.messageAttempted || turn.messageSent || messageToolAttempted(event, turn.blockedMessageCallIds)) {
      this.recordDiagnostic(turn.source, {
        runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
        failureStage: turn.messageSent ? null : 'external_message_attempt',
        failureCategory: turn.messageSent ? null : 'delivery_unknown',
        terminalState: event.success === true ? 'completed' : 'error',
        deliveryState: turn.messageSent ? 'sent_external' : 'suppressed_message_attempt',
        deliveryReceipt: turn.externalReceipt ?? null,
        recoveryAllowed: 'none', completedAt: this.now(),
      });
      return;
    }
    let answer = null;
    let deliveryKind = 'telegram-skill-read-v1';
    if (draft) {
      if (event.success !== true || event.error) {
        this.recordDiagnostic(turn.source, {
          runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
          failureStage: 'model', failureCategory: 'model_provider',
          terminalState: 'error', deliveryState: 'not_sent', recoveryAllowed: 'reconcile_only', completedAt: this.now(),
        });
        return;
      }
      answer = draft;
    } else if (turn.owner === 'host_preload_stop') {
      answer = turn.stopText;
      deliveryKind = 'telegram-preload-stop-v1';
    } else if (turn.owner === 'work_log_projection' || turn.projectionOnly) {
      this.recordDiagnostic(turn.source, {
        runId, taskId, deliveryOwner: turn.owner || 'work_log_projection', lastConfirmedStage: 'agent_end',
        terminalState: event.success === true ? 'completed' : 'error',
        deliveryState: turn.nativeArtifactDelivered ? 'suppressed_native_card' : 'not_sent',
        recoveryAllowed: 'none', completedAt: this.now(),
      });
      return;
    } else if (turn.owner === 'host_preload_read') {
      if (turn.nativeArtifactDelivered) {
        this.recordDiagnostic(turn.source, {
          runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
          terminalState: event.success === true ? 'completed' : 'error',
          deliveryState: 'suppressed_native_card', recoveryAllowed: 'none', completedAt: this.now(),
        });
        return;
      }
      answer = unverifiedScopedReadStop(this.router, context, identity) || finalReadText(event) || unavailableRead;
    } else if (turn.owner === 'host_direct_dm') {
      deliveryKind = 'telegram-direct-dm-v1';
      if (skillInfo.isWorkLog || skillInfo.hasNonReadEffect || skillInfo.pendingOrUnknown || skillInfo.writeRejected) {
        this.recordDiagnostic(turn.source, {
          runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
          terminalState: event.success === true ? 'completed' : 'error',
          deliveryState: 'suppressed_governed_skill', recoveryAllowed: 'none', completedAt: this.now(),
        });
        return;
      }
      if (turn.nativeArtifactDelivered) {
        this.recordDiagnostic(turn.source, {
          runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
          terminalState: event.success === true ? 'completed' : 'error',
          deliveryState: 'suppressed_native_card', recoveryAllowed: 'none', completedAt: this.now(),
        });
        return;
      }
      if (event.success !== true || event.error) {
        this.recordDiagnostic(turn.source, {
          runId, taskId, deliveryOwner: turn.owner, lastConfirmedStage: 'agent_end',
          failureStage: 'model', failureCategory: 'model_provider',
          terminalState: 'error', deliveryState: 'not_sent', recoveryAllowed: 'reconcile_only', completedAt: this.now(),
        });
        return;
      }
      answer = finalReadText(event) || unavailableRead;
    } else {
      return;
    }
    const answerProduced = answer !== unavailableRead;
    await this.reply({cleanedBody:text}, {...turn.original,
      privateFinal:{text:answer, current, sessionId:turn.sessionId, kind:deliveryKind, taskId}});
    const saved = this.store.lookup(this.receiptKey(turn.source));
    const confirmed = saved?.state === 'sent' && positive(saved.receipt);
    this.recordDiagnostic(turn.source, {
      runId, taskId, deliveryOwner: turn.owner,
      lastConfirmedStage: confirmed ? 'delivery_confirmed' : 'delivery_sending',
      failureStage: confirmed ? null : 'delivery_sending',
      failureCategory: confirmed ? null : 'delivery_unknown',
      terminalState: event.success === true ? 'completed' : 'error',
      deliveryState: confirmed ? 'sent' : (saved?.state || 'delivery_unknown'),
      deliveryReceipt: confirmed ? saved.receipt : null,
      recoveryAllowed: 'none', completedAt: this.now(),
    });
    this.api.logger.info?.('AgentBridge private read mode=message_tool_only owner=' + turn.owner + ' final=' +
      (answerProduced ? 'text' : 'unconfirmed') + ' delivery=' + (confirmed ? 'confirmed' : 'unknown'));
    return confirmed;
  }
  receiptKey(source) { return 'reply:' + hash(JSON.stringify([source.sessionKey, source.botRouteRef, source.sourceId])); }
  async reply(event, context) {
    const sessionKey = context.sessionKey, text = event.cleanedBody;
    if (!/^agent:[^:]+:telegram:(?:direct|dm):[1-9][0-9]*$/.test(sessionKey || '') ||
        typeof text !== 'string') return undefined;
    const source = this.sources.get(this.sourceKey(sessionKey, context.sourceId));
    if (!context.privateFinal && !source?.exclusive && !source?.pending && !source?.dailyWork && !source?.workLog) this.reference.lock(context);
    try {
      if (!this.store || !this.validTurn(source, context, text)) return handled;
      const sdk = await this.loadSessionSdk();
      const storePath = sdk.resolveStorePath(this.api.config.session?.store, { agentId: sessionKey.split(':')[1] });
      context.sessionId = context.privateFinal?.sessionId ?? sdk.getSessionEntry({ sessionKey, agentId: sessionKey.split(':')[1], storePath, readConsistency: 'latest' })?.sessionId ?? null;
      if (!this.validTurn(source, context, text) || !this.canSend(sdk, context)) return handled;
      const key = this.receiptKey(source);
      const original = this.store.lookup(key);
      if (original) {
        if (original.sourceTextSha256 === source.sourceTextSha256 && this.current(original)) await this.project(key, original);
        return handled; // sent, uncertain, refused, or interrupted: never replay.
      }
      const current = () => this.validTurn(source, context, text) && this.canSend(sdk, context)
        && !this.reference.blocked(context) && !this.coordinator.skillTrialForSession(sessionKey);
      let message, pending, workLog, read;
      if (context.privateFinal) {
        read = context.privateFinal;
        if (!read.current()) return handled;
        message = read.text;
      } else if (source.workLog) {
        if (!current()) return handled;
        try {
          workLog = await workLogReply({ source, text, client: this.reference.identity(sessionKey).client,
            coordinator: this.coordinator, current, signal: context.signal });
        } catch {
          workLog = { text: workLogUnavailable };
        }
        if (!current()) return handled;
        if (!workLog) return undefined; // Central explicitly selected a new or ordinary request.
        message = workLog.text;
      } else if (source.pending || source.dailyWork) {
        const { selection, ...scope } = source;
        const kind = source.dailyWork ? 'telegram-daily-work-v1' : 'telegram-pending-query-v1';
        if (!current() || !this.store.registerIfAbsent(key, { ...scope, kind,
          createdAt: this.now(), state: 'reading' })) return handled;
        try {
          pending = source.dailyWork
            ? await dailyWorkReply({ client: this.reference.identity(sessionKey).client, source, text,
              coordinator: this.coordinator, current, signal: context.signal })
            : await pendingReply({ router: this.router, coordinator: this.coordinator, source,
              callId: 'telegram-pending:' + hash(key), signal: context.signal, current });
        } catch {
          // Unknown result: never retry the read or fall back to the model.
          pending = { text: source.dailyWork ? dailyUnavailable : '本次未能确认 OA 待办结果，请在原任务查看登录或查询状态。' };
        }
        if (!pending || !current() || pending.current && !pending.current()) return handled;
        if (source.dailyWork && pending.presentation) workLog = pending;
        message = pending.text;
      } else if (source.exclusive) {
        const result = await exactCatalog(this.reference.identity(sessionKey), selectionRequest(text));
        if (!this.validTurn(source, context, text)) return handled;
        // An available named skill and an ordinary material constraint use the
        // normal agent. Only the central stop belongs to this native reply.
        if (!result.stop) return undefined;
        message = result.stop;
      } else {
        const resolved = await this.reference.resolve(text, context, { selection: source.selection,
          isCurrent: () => this.validTurn(source, context, text) });
        if (!resolved || !this.validTurn(source, context, text)) return handled;
        message = resolved.message;
      }
      let replyText = publicTimelineText(message);
      const adapter = await this.api.runtime.channel.outbound.loadAdapter('telegram');
      if (!replyText || !adapter?.sendPayload || !this.validTurn(source, context, text) || !this.canSend(sdk, context)) return handled;
      // Only escaped, bounded text reaches the SDK. Never accept the model's
      // choice of presentation, buttons, delivery target or transport.
      let wireText = replyText.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
      if (wireText.length > 3500) return handled;
      let payload = { text: wireText };
      const presentation = pending?.presentation || workLog?.presentation;
      if (presentation) {
        let rendered;
        try {
          rendered = await adapter.renderPresentation?.({ payload, presentation,
            ctx: { cfg: this.api.config, ...source.route, payload } });
        } catch { /* An unavailable card leaves only the safe text. */ }
        if (rendered && !rendered.mediaUrl && !rendered.mediaUrls?.length &&
            (!workLog || workLog.validButtons(rendered))) {
          payload = { ...rendered, text: wireText };
        } else if (workLog) {
          replyText = wireText = source.dailyWork ? dailyUnavailable : workLogUnavailable;
          payload = { text: wireText };
        }
      }
      if (read && !read.current()) return handled;
      if ((workLog || source.dailyWork) && !current()) return handled;
      if (!this.validTurn(source, context, text) || !this.canSend(sdk, context) ||
          pending?.current && !pending.current()) return handled;
      const { selection, ...sourceReceipt } = source;
      const record = { ...sourceReceipt, kind: source.exclusive ? 'telegram-skill-stop-v1' : 'telegram-reference-reply-v1', state: 'sending',
        originalMessageId: Number(source.sourceId), createdAt: this.now(), text: replyText, textSha256: hash(replyText) };
      if (workLog) {
        record.kind = 'telegram-work-log-recovery-v1';
        record.taskId = workLog.taskId ?? null;
      }
      if (read) {
        record.kind = read.kind || 'telegram-skill-read-v1';
        if (read.taskId) record.taskId = read.taskId;
      }
      if (pending) {
        this.store.update(key, value => {
          if (value?.state !== 'reading' || value.identityRef !== source.identityRef) throw Error('PENDING_QUERY_OWNER_CHANGED');
          return { ...value, state: 'sending', originalMessageId: record.originalMessageId,
            taskId: pending.taskId ?? null, text: replyText, textSha256: record.textSha256 };
        });
      } else if (!this.store.registerIfAbsent(key, record)) return handled;
      const capture = async result => {
        const receipt = checkedReceipt(result, source.route);
        if (!receipt) throw Error('REFERENCE_REPLY_RECEIPT_UNCONFIRMED');
        this.store.update(key, value => {
          if (!value || value.identityRef !== source.identityRef || value.receipt && value.receipt !== receipt) throw Error('REFERENCE_REPLY_RECEIPT_CONFLICT');
          if (this.store.entries().some(row => row.key !== key && row.value.botRouteRef === source.botRouteRef && row.value.receipt === receipt)) {
            throw Error('REFERENCE_REPLY_RECEIPT_REUSED');
          }
          return { ...value, state: 'sent', receipt };
        });
      };
      try {
        const result = await this.coordinator.withNativeDirectDelivery(sessionKey, () => adapter.sendPayload({
          cfg: singleAttemptConfig(this.api.config), ...source.route,
          ...(source.exclusive || pending || workLog || read ? { replyToId: source.sourceId } : {}), text: wireText, payload,
          formatting: { parseMode: 'HTML' }, onDeliveryResult: capture,
        }));
        if (this.store.lookup(key).state !== 'sent') await capture(result);
      } catch (error) {
        this.store.update(key, value => value?.state === 'sent' ? undefined : { ...value, state: sendFailure(error).outcome });
      }
      await this.project(key, this.store.lookup(key));
    } catch {
      this.api.logger.warn('AgentBridge reference reply retained without replay');
    }
    return handled;
  }
  async project(key, record) {
    if (record?.state !== 'sent' || record.projected || !positive(record.receipt) || !record.text ||
        hash(record.text) !== record.textSha256 || !this.current(record)) return;
    const ok = await this.coordinator.timelinePublisher?.capture({ sessionKey: record.sessionKey, role: 'assistant', text: record.text,
      event: { messageId: String(record.receipt), to: record.route.to },
      originalMessageId: record.originalMessageId, context: { channelId: 'telegram', conversationId: record.route.to,
        accountId: record.route.accountId }, taskId: record.taskId ?? null });
    if (ok) this.store.update(key, value => {
      if (value?.receipt !== record.receipt || value.state !== 'sent') return undefined;
      const { text, ...rest } = value; return { ...rest, projected: true, completedAt: this.now() };
    });
  }
  async recover({ binding, endpoint }) {
    if (!this.store || binding.channel !== 'telegram' || endpoint?.state !== 'active' || endpoint.clientType !== 'telegram' ||
        endpoint.agentHost !== 'openclaw' || peer(endpoint.externalSubject) !== String(binding.senderId) ||
        endpoint.route?.channel !== 'telegram' || peer(endpoint.route.to) !== String(binding.senderId) ||
        !sameTelegramAccount(endpoint.accountId, binding.accountId) || !sameTelegramAccount(endpoint.route.accountId, binding.accountId) ||
        ![undefined, null, ''].includes(endpoint.route.threadId)) return;
    try {
      const completed = [];
      for (const { key, value } of this.store.entries()) {
        if (value.state === 'sent' && value.projected) {
          completed.push({ key, order: value.completedAt ?? value.receipt ?? 0, completedAt: value.completedAt });
          continue;
        }
        if (value.state !== 'sent' || value.projected || value.endpointKey !== binding.key || value.sessionKey !== endpoint.conversationRef) continue;
        const originalIdentity = hash(JSON.stringify([binding.key, value.endpointKey, this.router.catalogCacheKeyForBinding(binding) || null]));
        if (value.identityRef !== originalIdentity || value.botRouteRef !== telegramBotRouteRef(this.api.config, binding.accountId, binding.senderId) ||
            value.hostInstanceId !== hostContextMeta()[HOST_CONTEXT_META_KEY].hostInstanceId) continue;
        if (!this.router.restoreSessionBinding({ sessionKey: value.sessionKey, bindingKey: binding.key })) continue;
        this.coordinator.bindDeliveryRoute({ sessionKey: value.sessionKey, ...endpoint.route });
        await this.project(key, value);
      }
      compactCompletedEntries(this.store, completed, { now: this.now() });
      if (this.diagnosticsStore) {
        const diagCompleted = this.diagnosticsStore.entries()
          .filter(row => row.value?.completedAt)
          .map(row => ({ key: row.key, order: row.value.completedAt, completedAt: row.value.completedAt }));
        compactCompletedEntries(this.diagnosticsStore, diagCompleted, { now: this.now() });
      }
    } catch { this.api.logger.debug?.('AgentBridge reference projection retained for recovery'); }
  }
}

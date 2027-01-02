// The provider, channel hooks and Context Engine can be registered by separate
// plugin instances. Share the current, one-use route only in the Gateway process.
import { randomUUID } from "node:crypto";
import { runtimeModelSupported } from "./conversation-runtime.js";
import { capability } from "./conversation-page.js";
import { sharedUpload, appendUpload } from "./conversation-media.js";
import { registerConversationProvider, runtimeReply } from "./conversation-provider.js";
import { authorizeConversation, conversationCall, conversationMeta, digest, openConversation, parseOnce, stopTicket, UNAVAILABLE } from "./conversation-turn.js";
import { sameTelegramAccount, telegramBotRouteRef } from "./telegram-identity.js";
import { plainMessage, plainDispatch } from "./telegram-pending.js";

const PROVIDER = "agentbridge-shared";
const ENGINE = "agentbridge-interactions";
const WEB = /^agent:[^:]+:agentbridge-workspace:direct:/iu;
const TG = /^agent:[^:]+:telegram:(?:direct|dm):([1-9][0-9]*)$/iu;
const SLASH = /^agent:([^:]+):telegram:slash:([1-9][0-9]*)$/u;
const COMMAND = /^\/(?:threads|private|pause|resume|use(?: [0-9a-f]{8})?|newchat(?: .{1,48})?)$/u;
const NAVIGATION = /^\/(?:pending|continue|stop|cancel|status|start|agentbridge(?: pending| status)?)$/u;
const MARKER = "[AgentBridge 已隔离的共享文字]";
const peer = value => String(value ?? "").replace(/^telegram:/u, "");
const text = value => typeof value === "string" ? value :
  Array.isArray(value) ? value.map(item => item.text || "").join("") : "";
const routed = key => TG.test(key) || WEB.test(key);

// The native channel supplies the private reply target. Only its numeric id
// reaches Central, where the exact outbound receipt and pairing are verified.
function quotedReply(input, event, context, id, raw, upload) {
  const refs = [input.ReplyToId, input.ReplyToIdFull, event.replyToId, event.replyToIdFull,
    event.metadata?.replyToId, context.replyToId].filter(value => value != null && value !== "");
  const target = Number(input.ReplyToId || input.ReplyToIdFull);
  if (!Number.isSafeInteger(target) || target <= 0 || target >= Number(id) || !refs.length ||
      refs.some(value => String(value) !== String(target)) || input.ReplyToIsExternal ||
      input.ReplyToForwardedFrom || input.ExternalReply) return null;
  if (upload) return target;
  const clean = obj => ({...obj,replyToId:null,replyToIdFull:null,replyToBody:null});
  if (!plainMessage({...clean(event),metadata:clean(event.metadata)},clean(context)) ||
      !plainDispatch({...input,ReplyToId:null,ReplyToIdFull:null,ReplyToBody:null},id,raw)) return null;
  return target;
}

function configured(config, modelId) {
  const provider = config.models?.providers?.[PROVIDER];
  const selected = model => (typeof model === "string" ? model : model?.primary) === PROVIDER + "/" + modelId &&
    !model?.fallbacks?.length;
  return config.plugins?.slots?.contextEngine === ENGINE && selected(config.agents?.defaults?.model) &&
    (config.agents?.list || []).every(agent => !agent.model || selected(agent.model)) &&
    provider?.api === "openai-completions" && provider.models?.some(model =>
      model.id === modelId && (!model.api || model.api === provider.api));
}

function projected(history, model) {
  const zero = {input:0, output:0, totalTokens:0, cacheRead:0, cacheWrite:0};
  return history.flatMap(pair => [
    {role:"user", content:pair.prompt, timestamp:Date.now()},
    {role:"assistant", content:[{type:"text",text:pair.answer}], timestamp:Date.now(),
      api:"openai-completions", provider:PROVIDER, model, stopReason:"stop",
      usage:{...zero,cost:{...zero,total:0}}},
  ]);
}

// OpenClaw stamps historical users at the prompt boundary. The provider
// receives the original central strings, never these rendered timestamps.
function matchingContent(message, expected) {
  const value = text(message.content);
  return value === expected || (message.role === "user" &&
    value.replace(/^\[[A-Za-z]{3} \d{4}-\d{2}-\d{2} \d{2}:\d{2}[^\]]*\] /u, "") === expected);
}

function matches(messages, pairs) {
  const actual = messages.filter(m => ["user","assistant","tool","toolResult"].includes(m.role));
  return actual.length === pairs.length * 2 && pairs.every((pair,i) =>
    actual[i*2].role === "user" && matchingContent(actual[i*2],pair.prompt) &&
    actual[i*2+1].role === "assistant" && matchingContent(actual[i*2+1],pair.answer));
}

function pinnedDefault(config, pinned) {
  const selected = model => (typeof model === "string" ? model : model?.primary) === pinned &&
    !model?.fallbacks?.length;
  return selected(config.agents?.defaults?.model) &&
    (config.agents?.list || []).every(agent => !agent.model || selected(agent.model));
}

export function registerConversations(api, {modelId, runtimeModel, router, sharedState, telegramReferenceReply, loadRuntimeSdk, bindTelegram}) {
  if (!modelId && !runtimeModel) return null;
  const ready = () => runtimeModel ? !modelId &&
    pinnedDefault(api.runtime?.config?.current?.() || api.config, runtimeModel) :
    configured(api.runtime?.config?.current?.() || api.config,modelId);
  function toolRoute(native) {
    if (!native) return;
    if (!runtimeModel) return {model:PROVIDER + "/" + modelId, mode:"nativeStep", protocol:"chat"};
    if (runtimeModelSupported(runtimeModel) && api.runtime?.version === "2026.7.1") {
      return {model:runtimeModel, mode:"nativeStep", protocol:"responses"};
    }
  }
  if (!router.enabled || !ready()) throw new Error("Invalid AgentBridge shared model route");
  const {routes, tickets, received, sharedRuns} = sharedState.conversations ||= {
    routes:new Map(), tickets:new Map(), received:new Map(), sharedRuns:new Set(),
  };
  const documentSenders = new WeakMap();
  router.conversationMeta = binding => conversationMeta(api.config,binding);
  if (!runtimeModel) {
    registerConversationProvider(api, {providerId:PROVIDER, modelId, tickets});
    api.on("before_model_resolve", (_event, context) => {
      if (routed(context.sessionKey)) return {providerOverride:PROVIDER, modelOverride:modelId};
    });
  }

  function active(route) {
    return route.scope && routes.get(route.key) === route && route.expires > Date.now() && ready() &&
      router.endpointKeyForSession(route.key) === route.scope.endpointKey &&
      router.resolvePinnedSession({sessionKey:route.key})?.binding?.key === route.bindingKey;
  }
  function install(key, fields) {
    const previous = routes.get(key);
    if (previous?.sessionId) tickets.delete(previous.sessionId);
    if (previous?.stop) void previous.stop();
    const route = {...fields, key, expires: Date.now()+300_000};
    if (TG.test(key)) {
      // Random per-dispatch correlation only. Never log route, answer or MCP data.
      const trace = randomUUID();
      route.trace = (stage, status, start) => {
        const elapsedMs = Math.round(performance.now() - start);
        api.logger.info?.("AgentBridge shared Telegram " + JSON.stringify({trace, stage, status, elapsedMs}));
      };
    }
    routes.set(key, route);
    return route;
  }
  const isSharedRun = (key,run) => Boolean(run && sharedRuns.has(JSON.stringify([key,run])));
  function remember(key, run) {
    sharedRuns.add(JSON.stringify([key,run]));
    if (sharedRuns.size > 1024) sharedRuns.delete(sharedRuns.values().next().value);
  }
  const isolated = (key,run) => routed(key) && (routes.get(key)?.mode !== "legacy" || isSharedRun(key,run));
  async function bind({sessionKey:key, endpointKey, turnRef, message, client, binding, trial}) {
    if (!WEB.test(key) || !ready()) return false;
    const shared = turnRef.startsWith("shared:");
    let route;
    if (shared) {
      if (!message || trial) return false;
      route = toolRoute((await authorizeConversation(api.config,client,binding)).native);
      remember(key, turnRef);
    }
    install(key, {mode:shared ? "pending" : "legacy", client, bindingKey:binding.key, message, toolRoute:route,
      scope:{endpointKey, requestKey:turnRef, runId:turnRef}});
    return true;
  }

  // Message hooks run before command dispatch. Defer all ordinary business and
  // timeline handling until central intake verifies the original message.
  function capture(event, context, resume) {
    const key = event.sessionKey || context.sessionKey;
    if (WEB.test(key)) return isolated(key);
    if (!TG.test(key) && !(SLASH.test(key) && event.content === "/status")) return false;
    if (context.channelId === "telegram" && event.messageId) {
      received.set(JSON.stringify([key,String(event.messageId)]), {event,context,resume});
      if (received.size > 512) received.delete(received.keys().next().value);
    }
    return true;
  }

  async function approved(route, answer) {
    const store = (display, fileCount) => Object.assign(route, {display, fileCount});
    if (!await route.deliver(answer, store).catch(() => false) || !active(route)) return false;
    route.approvedDigest = digest(answer.trim());
    return true;
  }

  function sendShared(route, text, send) {
    const current = () => routes.get(route.key) === route && (route.mode === "stop" || active(route));
    const confirmed = route.mode === "shared" && route.approvedDigest === digest(text.trim());
    const scope = {...route.scope, answerHash:digest(text.trim())};
    const display = confirmed && route.display;
    const receipt = display ? {presentationVersion:3, partCount:display.parts.length,
      displayHash:display.displayHash} : {presentationVersion:2, partCount:1};
    const present = async data => {
      if (!confirmed) return false;
      const start = performance.now();
      try {
        const reply = await conversationCall(route.client, "present", {
          ...scope, ...data, ...receipt,
        }, 4000);
        route.presented = data.complete && reply?.allowed === true;
        route.trace("present", route.presented ? "verified" : data.complete ? "denied" : "failed", start);
        return reply;
      } catch (error) {
        route.trace("present", "transport", start);
        throw error;
      }
    };
    // Only the private sender can obtain the file bytes. No file handle or
    // contents are attached to the model's request or the outgoing text.
    const files = confirmed && route.fileCount ? {
      count: route.fileCount,
      claim: () => conversationCall(route.client, "fileClaim", scope, 45000),
      ack: data => conversationCall(route.client, "fileAck", {...scope, ...data}),
    } : null;
    // A receipt for the previous fragment cannot authorize the next send.
    // Re-read the run-bound approval without replacing the frozen display.
    const revalidate = async () => {
      let same = false;
      return current() && await route.deliver(text, (shown, count) => {
        same = shown?.displayHash === display.displayHash && shown.parts.length === display.parts.length
          && count === route.fileCount;
      }) && same && current();
    };
    return send?.(text, current,
      messageIds => present({messageIds, complete:true}),
      messageIds => present({messageIds, complete:false, deliveryState:messageIds.length ? "partial" : "failed"}),
      files, display?.parts, revalidate);
  }

  // Native /status has its own slash key. A full private target is trusted
  // only after both SDK hooks agree on the original message and sender.
  function nativeTarget(key, sender, id, input, source, event) {
    const slash = SLASH.exec(input.SessionKey);
    const cmd = input.CommandTurn, message = source?.event, channel = source?.context;
    if (!message || !slash || slash[1] !== key.split(":")[1] || slash[2] !== sender ||
        input.CommandTargetSessionKey !== key || input.CommandSource !== "native" ||
        input.CommandAuthorized !== true || cmd?.kind !== "native" || cmd.source !== "native" ||
        cmd.authorized !== true || cmd.body !== "/status" || input.RawBody !== cmd.body ||
        input.To !== "slash:" + sender || input.ChatType !== "direct" || input.ParentSessionKey ||
        input.ModelParentSessionKey || input.OriginatingChannel !== "telegram" ||
        input.OriginatingTo !== "telegram:" + sender || input.From !== input.OriginatingTo ||
        String(input.SenderId) !== sender || message.sessionKey !== input.SessionKey ||
        channel.sessionKey !== input.SessionKey || message.content !== cmd.body ||
        channel.channelId !== "telegram" || peer(channel.conversationId) !== sender ||
        peer(message.senderId) !== sender || peer(message.from) !== sender ||
        !sameTelegramAccount(channel.accountId,input.AccountId) ||
        !Number.isSafeInteger(input.Timestamp) || message.timestamp !== input.Timestamp ||
        !/^[1-9][0-9]{0,17}$/u.test(id) || !plainDispatch(input,id,cmd.body) ||
        !plainMessage(message,channel) || event.isTailDispatch || event.sendPolicy !== "allow" ||
        [message.threadId,channel.threadId,input.MessageThreadId,event.originatingThreadId].some(v=>v!=null))
      return false;
    bindTelegram?.({sessionKey:key, senderId:sender}, {channelId:"telegram",
      conversationId:input.OriginatingTo,accountId:input.AccountId});
    return true;
  }

  async function privateStatus(ctx) {
    const key = ctx.sessionKey, sender = TG.exec(key)?.[1];
    if (!sender || !ready() || ctx.agentId !== key.split(":")[1] || ctx.channel !== "telegram" ||
        ctx.isAuthorizedSender !== true || String(ctx.senderId) !== sender ||
        ctx.from !== "telegram:" + sender || ctx.to !== ctx.from ||
        ctx.messageThreadId != null || ctx.threadParentId != null ||
        !["/agentbridge","/agentbridge status"].includes(ctx.commandBody)) return;
    // No message id/time is available here. No synthetic turn, delivery receipt or private queue.
    const identity = router.resolve({sessionKey:key,channel:"telegram",senderId:sender,accountId:ctx.accountId});
    const endpointKey = identity?.binding?.key;
    const live = () => api.runtime?.config?.current?.() || api.config;
    const routeRef = telegramBotRouteRef(live(),ctx.accountId,sender);
    const current = () => {
      const pinned = router.resolvePinnedSession({sessionKey:key,channel:"telegram",accountId:ctx.accountId});
      return ready() && pinned?.bound && pinned.binding.key === endpointKey && pinned.client === identity.client &&
        router.endpointKeyForSession(key) === endpointKey && pinned.binding.channel === "telegram" &&
        String(pinned.binding.senderId) === sender && sameTelegramAccount(ctx.accountId,pinned.binding.accountId) &&
        telegramBotRouteRef(live(),ctx.accountId,sender) === routeRef;
    };
    const selected = toolRoute(true);
    if (!identity?.bound || !endpointKey || !routeRef || !selected || !current()) return;
    const reply = await conversationCall(identity.client,"privateStatus",{endpointKey,routeRef,toolRoute:selected});
    if (current() && reply?.mode === "status" && typeof reply.answer === "string" && reply.answer.length <= 2000)
      return {text:reply.answer};
  }

  async function telegram(event, context, legacy) {
    const input = event.ctx || {}, key = event.sessionKey || input.SessionKey;
    const sender = TG.exec(key)?.[1];
    if (!sender && SLASH.test(input.SessionKey) && input.RawBody === "/status")
      return {handled:true,queuedFinal:false,counts:{tool:0,block:0,final:0}};
    if (!sender) return WEB.test(key) && isolated(key) ? undefined : legacy();
    const id = String(input.MessageSidFull ?? input.MessageSid ?? input.MessageSidFirst ?? "");
    const slash = SLASH.test(input.SessionKey);
    const index = JSON.stringify([slash ? input.SessionKey : key,id]);
    const source = received.get(index);
    received.delete(index);
    const startIntake = performance.now();
    if (slash && !nativeTarget(key,sender,id,input,source,event)) {
      api.logger.warn("AgentBridge shared Telegram rejected native command evidence");
      return {handled:true,queuedFinal:false,counts:{tool:0,block:0,final:0}};
    }
    const target = slash ? {...event,ctx:{...input,SessionKey:key}} : event;
    let senderForTurn, intake = "source";
    const dispatch = async text => {
      let sent = false;
      const route = routes.get(key);
      const start = performance.now();
      try {
        if (runtimeModel) {
          route.ownDelivery = true;
          sent = await sendShared(route, text, senderForTurn);
        } else {
          sent = event.sendPolicy === "allow" && !event.suppressUserDelivery &&
            context.dispatcher.sendFinalReply({text,replyToId:id});
        }
      } catch { /* A send with an unknown outcome must never be replayed. */ }
      if (runtimeModel) {
        const answer = route?.approvedDigest === digest(text.trim()) && text !== UNAVAILABLE;
        const status = !sent ? "unknown" : !answer ? "notice" :
          route.presented ? "confirmed" : "unconfirmed";
        route?.trace?.("dispatch", status, start);
        if (status !== "confirmed") api.logger.warn("AgentBridge shared Telegram answer " + status);
      }
      context.recordProcessed?.("completed", {reason:"agentbridge-shared"});
      context.markIdle?.("message_completed");
      return {handled:true, queuedFinal:Boolean(sent),counts:{tool:0,block:0,final:sent ? 1 : 0}};
    };
    const reply = reason => {
      const stopped = install(key, {...stopTicket(reason),sourceId:id,runId:event.runId});
      stopped.trace?.("intake",intake,startIntake);
      return dispatch(stopped.reason);
    };
    try {
      const identity = router.resolvePinnedSession({sessionKey:key});
      const receivedMessage = source?.event;
      const binding = identity?.binding;
      const endpointKey = router.endpointKeyForSession(key);
      const account = source?.context?.accountId;
      if (!source || !identity?.bound || !endpointKey || !/^[1-9][0-9]*$/u.test(id) ||
          target.ctx.SessionKey !== key || input.ChatType !== "direct" || input.ParentSessionKey ||
          binding.channel !== "telegram" || String(binding.senderId) !== sender ||
          peer(receivedMessage.senderId) !== sender || peer(receivedMessage.from) !== sender ||
          peer(input.From) !== sender || peer(source.context.conversationId) !== sender ||
          !sameTelegramAccount(account, binding.accountId) || !sameTelegramAccount(account, input.AccountId) ||
          event.isTailDispatch || event.sendPolicy !== "allow") return reply();
      intake = "identity";
      const {routeRef, native} = await authorizeConversation(api.config,identity.client,binding);
      if (!routeRef || routeRef !== telegramBotRouteRef(api.config,account,sender)) return reply();
      const requestKey = "tg:" + endpointKey.slice(9) + ":" + id;
      const raw = input.BodyForCommands || input.RawBody || input.Body;
      const media = input.MediaPath || input.MediaPaths?.length;
      const replyTo = quotedReply(input, receivedMessage, source.context, id, raw, media);
      const upload = runtimeModel && sharedUpload(receivedMessage,input,id,replyTo);
      const message = upload ? upload.message : typeof raw === "string" ? raw.trim() : "";
      const stamp = receivedMessage.timestamp ?? input.Timestamp;
      const receivedAt = Number.isSafeInteger(stamp) ? Math.floor(stamp > 1e12 ? stamp/1000 : stamp) : 0;
      const plain = !media && !event.inboundAudio && !event.images?.length && (replyTo ||
        plainMessage(receivedMessage,source.context) && plainDispatch(input,id,raw)) &&
        receivedMessage.content?.trim() === message && message && message.length <= 20000;
      const once = typeof raw === "string" && raw.trimStart().startsWith("/once");
      const limited = once && plain && !replyTo && !upload && !input.ExternalReply &&
        !input.ReplyToIsExternal && !input.ForwardFrom && !input.Quote && parseOnce(message);
      const intent = once ? (limited ? {kind:"limitedText",inputHash:digest(message),bodyHash:digest(limited.body),
        turnLimits:limited.turnLimits} : {kind:"unsupported"}) :
        upload ? upload.intent : plain && !replyTo && COMMAND.test(message) ? {kind:"command",command:message} :
        plain && (!message.startsWith("/") || NAVIGATION.test(message)) ? {kind:"text",inputHash:digest(message),...(replyTo ? {replyTo} : {})} :
        {kind:"unsupported"};
      const scope = {endpointKey,requestKey,routeRef};
      if (runtimeModel || native && telegramReferenceReply?.sharedSender) {
        intake = "sender";
        senderForTurn = await telegramReferenceReply.sharedSender(target, context,
          {sessionKey:key,sourceId:id,routeRef,endpointKey});
      }
      if (slash && !senderForTurn) return reply();
      intake = senderForTurn ? "central" : "no_sender";
      const decision = await conversationCall(identity.client,"receive",{...scope,receivedAt,...intent,headProtocol:1});
      // A pre-upgrade response must never release the raw Telegram update
      // into the host's private transcript, even if the user quoted a message.
      if (once && !limited) return reply("请单独发纯文本，如 /once noHistory,noFetch 你的问题。");
      if (decision?.mode !== "shared" || (intent.kind !== "text" && !limited && !upload)) return reply(decision?.reason);
      if (upload) await appendUpload(api,identity.client,scope,upload.files);
      const route = install(key,{mode:"pending", client:identity.client, bindingKey:binding.key, message, sourceId:id,
        privateSender:Boolean(senderForTurn), toolRoute:toolRoute(native),
        scope:{...scope,runId:randomUUID()}});
      route.trace?.("intake",senderForTurn ? "accepted" : "no_sender",startIntake);
      if (!runtimeModel) {
        if (senderForTurn) documentSenders.set(route, senderForTurn);
        return undefined;
      }
      // Own delivery in this inbound dispatch. A short-circuited native
      // before_agent_reply can otherwise finish with no queued Telegram reply.
      route.runId = event.runId;
      if (route.runId) remember(key, route.runId);
      const result = await openReply(route);
      if (routes.get(key) !== route) return {handled:true,queuedFinal:false,counts:{tool:0,block:0,final:0}};
      return dispatch(result.reply.text);
    } catch {
      return reply();
    }
  }

  async function beforeReply(event, context, legacy) {
    const key = context.sessionKey;
    if (!routed(key)) return legacy();
    const route = routes.get(key);
    if (route?.mode === "legacy" && active(route)) return legacy();
    if (!route || route.mode !== "pending" || !active(route) || !event.cleanedBody?.includes(route.message) ||
        (runtimeModel && WEB.test(key) && ((context.trigger && context.trigger !== "user") ||
          (context.runId && context.runId !== route.scope.runId)))) {
      api.logger.warn("AgentBridge conversation rejected ingress");
      return {handled:true,reply:{text:UNAVAILABLE}};
    }
    if (context.runId) remember(key, context.runId);
    return openReply(route);
  }

  async function openReply(route) {
    const key = route.key;
    route.mode = "opening";
    const result = await openConversation({...route, mediaCapability:capability(api,runtimeModel),
      active:() => active(route),
      touch:() => { if (routes.get(key) === route) route.expires = Math.max(route.expires, Date.now() + 300_000); }});
    Object.assign(route,result);
    if (route.mode !== "shared") {
      api.logger.warn("AgentBridge conversation stopped at open");
      return {handled:true,reply:{text:route.reason || UNAVAILABLE}};
    }
    if (runtimeModel) {
      const answer = await runtimeReply(api, runtimeModel, route, () => active(route), loadRuntimeSdk);
      const allowed = active(route) && (!TG.test(key) || await approved(route, answer));
      // Gateway persists short-circuit replies as "gateway-injected" without
      // before_message_write. Workspace gets the answer from gateway_result
      // after Central checks the accepted run and current viewer again.
      const text = WEB.test(key) && answer !== UNAVAILABLE ? MARKER : answer;
      return {handled:true,reply:{text:allowed ? text : UNAVAILABLE}};
    }
  }

  if (!runtimeModel) api.registerContextEngine(ENGINE, () => ({
    info:{id:ENGINE,name:"AgentBridge conversations"},
    async ingest() { return {ingested:false}; },
    async compact() { return {ok:false,compacted:false,reason:"Central text projections are bounded"}; },
    async assemble({sessionKey:key, sessionId, messages}) {
      const route = routes.get(key);
      const shared = route?.mode === "shared" && !route.ended && active(route);
      const legacy = !routed(key) || (route?.mode === "legacy" && active(route));
      const clean = shared ? projected(route.history,modelId) : legacy ?
        messages.filter(m => !text(m.content).includes(MARKER) && !m.runId?.startsWith?.("shared:")) : [];
      if (route) route.assembled = sessionId;
      return {messages:clean,estimatedTokens:Math.ceil(JSON.stringify(clean).length / 2)};
    },
  }));
  api.on("before_agent_run",(event, context) => {
    const {sessionKey:key,sessionId,runId} = context;
    const route = routes.get(key);
    if (runtimeModel) {
      if (!routed(key) || (route?.mode === "legacy" && active(route) && !isSharedRun(key, runId) && !String(runId).startsWith("shared:"))) {
        return {outcome:"pass"};
      }
      return {outcome:"block",reason:"Shared reply requires plugin handling",message:UNAVAILABLE};
    }
    if (!routed(key)) {
      tickets.set(sessionId,{mode:"legacy",runId,expires:Date.now()+300_000});
      return {outcome:"pass"};
    }
    if (context.modelProviderId !== PROVIDER || context.modelId !== modelId) {
      api.logger.warn("AgentBridge conversation rejected model route");
      tickets.delete(sessionId);
      if (route?.stop) void route.stop();
      return {outcome:"block",reason:"Unexpected shared conversation provider",message:UNAVAILABLE};
    }
    const ok = route && !route.ended && sessionId && runId && active(route) && route.assembled === sessionId &&
      !(route.mode === "legacy" && (isSharedRun(key,runId) || String(runId).startsWith("shared:"))) &&
      (route.mode === "legacy" || (route.mode === "shared" && !route.runId &&
      (!WEB.test(key) || route.scope.runId === runId) && event.prompt?.includes(route.message) &&
      matches(event.messages,route.history)));
    if (route?.mode !== "legacy" && runId) {
      remember(key, runId);
    }
    if (ok) Object.assign(route,{sessionId,runId});
    else {
      api.logger.warn("AgentBridge conversation rejected stale or inconsistent run");
      if (route?.stop) void route.stop();
    }
    tickets.set(sessionId,ok ? route : {...stopTicket(),runId,expires:Date.now()+30000});
    return {outcome:"pass"};
  });
  api.on("before_message_write",(event,context) => {
    const key = event.sessionKey || context.sessionKey;
    if (!isolated(key,event.message?.runId || context.runId)) return;
    if (!WEB.test(key) || !["user","assistant"].includes(event.message?.role)) return {block:true};
    // Preserve the authoritative Web run anchor while dropping shared content.
    return {message:{...event.message,content:[{type:"text",text:MARKER}]}};
  });
  function end(context) {
    const ticket = tickets.get(context.sessionId);
    if (!ticket || ticket.runId !== context.runId) return;
    tickets.delete(context.sessionId);
    if (ticket.stop) {
      void ticket.stop();
      // The delivery check needs the original binding but no prompt or snapshot.
      ticket.ended = true;
      delete ticket.history;
      delete ticket.skillSystem;
      delete ticket.directReply;
      delete ticket.message;
      delete ticket.nativeReply;
    }
  }
  async function delivery(event,key,runId) {
    if (!TG.test(key)) return;
    const route = routes.get(key);
    if (isSharedRun(key,runId) && route?.runId !== runId) return {cancel:true};
    if (event.kind !== "final") return {cancel:true};
    const answer = event.payload?.text;
    if (!route?.sourceId) return {cancel:true};
    if (route.ownDelivery) return {cancel:true};
    const reply = text => ({payload:{text,replyToId:route.sourceId}});
    if (route.mode === "stop" && route.reason === answer) return reply(answer);
    if (route.mode === "shared" && await approved(route, answer)) {
      if (route.ownDelivery) return {cancel:true};
      const sender = documentSenders.get(route);
      documentSenders.delete(route);
      if (!route.fileCount && !route.display) return reply(answer);
      // The normal dispatcher provides no verified file receipt. Take over
      // this reply once and suppress any automatic second send.
      route.ownDelivery = true;
      if (sender) await sendShared(route, answer, sender).catch(() => {});
      return {cancel:true};
    }
    await route?.stop?.();
    return reply(UNAVAILABLE);
  }
  return {bind, capture, telegram, privateStatus, beforeReply, isolated, end, delivery};
}

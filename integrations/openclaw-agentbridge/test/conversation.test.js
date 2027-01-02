import { createHash } from "node:crypto";
import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { TelegramReferenceReply } from "../lib/telegram-reference-reply.js";
import { registerConversations } from "../lib/conversation.js";
import { OPENCLAW_HOST_INSTANCE_ID, OPENCLAW_HOST_VERSION } from "../lib/host-contract.js";
import { openConversation, digest, UNAVAILABLE } from "../lib/conversation-turn.js";
import { parseProposalSentinel } from "../lib/conversation-provider.js";

import { runNativeSession } from "../lib/conversation-native.js";

test("slow preview never stalls provider chunks or outlives the final answer", async () => {
  const ack = Promise.withResolvers();
  const previews = [];
  let drained = false, settled = false;
  const run = runNativeSession({
    request: { proof: {step: 1}, allowed: new Set(), body: {} },
    scope: {endpointKey: "workspace:test"}, active: () => true,
    async call(action, data) {
      if (action === "check") return { allowed: true };
      previews.push([action, data.text, data.attempt]);
      return ack.promise;
    },
    async send(body, allowed, check, preview) {
      await check();
      for (const part of ["一", "二", "三"]) await preview(part);
      drained = true;
      return { answer: "一二三" };
    },
  }).finally(() => { settled = true; });
  await new Promise(resolve => setImmediate(resolve));
  const observed = [drained, settled];
  ack.resolve({allowed: true});
  assert.equal((await run).answer, "一二三");
  assert.deepEqual(observed, [true, false]);
  assert.deepEqual(previews, [["provisional", "一", 1]]);
});

const WEB = "agent:main:agentbridge-workspace:direct:entry";
const TG = "agent:main:telegram:direct:501";
const GATEWAY = "agentbridge-shared";
const SHARED = {mode:"shared",turnId:"turn",snapshotId:"snapshot",history:[{prompt:"from-pi",answer:"from-nano"}]};
const MARKER = "[AgentBridge 已隔离的共享文字]";
const MESSAGE = "plain question";
const PROFILE = {conversationVersion:1,host:{hostInstanceId:OPENCLAW_HOST_INSTANCE_ID,
  hostVersion:OPENCLAW_HOST_VERSION, acceptedLevel:"L3"}};

function fixture(options = {}) {
  const calls = [], hooks = {}, state = {};
  const binding = {key:"telegram:*:501", channel:"telegram", senderId:"501"};
  const client = {async callTool(name, args, {meta}) {
    assert.equal(meta["io.agentbridge/host-context"].agentHost,"openclaw");
    if (name === "agentbridge_host_identity_profile") {
      assert.equal(meta["io.agentbridge/conversation-version"],1);
      assert.equal(meta["io.agentbridge/conversation-telegram"].endpointKey,binding.key);
      return options.profile ?? PROFILE;
    }
    assert.equal(name, "agentbridge_host_conversation");
    calls.push(args);
    if (args.action === "finish" && options.finish) return options.finish(args);
    if (options.delivery && ["deliver","fileClaim","fileAck"].includes(args.action)) return options.delivery(args,entry,api.config);
    if (args.action === "present" && options.present) return options.present(entry);
    if (args.action === "open") return options.open ?? SHARED;
    if (args.action === "propose" && options.propose) return options.propose(args.data);
    if (args.action === "receive") return options.receive ?? {mode:"shared"};
    return {allowed:options.reject !== args.action};
  }};
  const router = {enabled:true, resolvePinnedSession:() => ({bound:true,binding,client}),
    endpointKeyForSession:key => key === WEB ? "workspace:user" : binding.key};
  const api = {
    on(name, callback) { hooks[name] = callback; },
    logger: {warn() {}, info:options.info},
    registerProvider(provider) { assert.equal(provider.id,GATEWAY); },
    registerContextEngine(name, factory) { hooks.engine = factory(); },
    config: {
      channels:{telegram:{botToken:"101:fixture"}},
      agents:{defaults:{model:{primary:GATEWAY+"/test",fallbacks:options.fallbacks || []}}},
      plugins:{slots:{contextEngine:"agentbridge-interactions"}},
      models:{providers:{[GATEWAY]:{api:"openai-completions",models:[{id:"test"}]}}},
    },
  };
  const runtimeModel = options.complete ? GATEWAY + "/test" : undefined;
  if (runtimeModel) {
    api.runtime = {llm:{complete:options.complete}};
    api.registerProvider = assert.fail;
    delete api.config.plugins.slots.contextEngine;
  }
  const native = [], entry = {sessionId:"original"};
  const reference = {identity:router.resolvePinnedSession, fingerprint:()=>"original"};
  const coordinator = {
    sessionRoutes:new Map([[TG,{channel:"telegram",to:"501",accountId:"default"}]]),
    withNativeDirectDelivery:async (_,send)=>send(),
    saveMediaBufferImpl:options.save,
  };
  const telegramReferenceReply = new TelegramReferenceReply({api,router,coordinator,reference,
    sharedState:state,store:null,loadSessionSdk:async()=>({
      resolveStorePath:()=>"store",getSessionEntry:()=>entry,resolveSendPolicy:()=>entry.policy || "allow",
    })});
  if (options.delivery) api.runtime ||= {};
  if (runtimeModel || options.delivery) api.runtime.channel = {outbound:{loadAdapter:async()=>{
    options.beforeSend?.(entry);
    return {async sendPayload(payload) {
      native.push(payload);
      if (options.send) return options.send(payload);
      return {messageId:"456",chatId:"501"};
    }};
  }}};
  const plugin = registerConversations(api,{router,telegramReferenceReply, modelId:runtimeModel ? undefined : "test", runtimeModel, sharedState:state});
  const bind = () => plugin.bind({client,binding,sessionKey:WEB,endpointKey:"workspace:user",turnRef:"shared:key",message:MESSAGE});
  const context = (key=WEB) => ({sessionKey:key,sessionId:"sid",runId:"shared:key",modelProviderId:GATEWAY,modelId:"test"});
  async function assemble(ctx) {
    await plugin.beforeReply({cleanedBody:MESSAGE},ctx,assert.fail);
    return (await hooks.engine.assemble({...ctx,messages:[{role:"user",content:"local-secret"}]})).messages;
  }
  return {plugin,client,hooks,calls,native,bind,context,assemble,tickets:state.conversations.tickets};
}

test("shared web turns require an approved gateway route, fresh credentials and no fallback", async () => {
  assert.throws(() => fixture({fallbacks:["unapproved"]}));
  await assert.rejects(fixture({profile:{...PROFILE,conversationVersion:undefined}}).bind());
  const {bind,context,plugin,hooks,calls,assemble,tickets} = fixture();
  assert.equal(await bind(),true);
  const ctx = context();
  assert.ok(plugin.isolated(WEB));
  const messages = await assemble(ctx);
  assert.deepEqual(messages.map(m => m.role),["user","assistant"]);
  assert.ok(!JSON.stringify(messages).includes("local-secret"));
  messages[0].content = "[Sat 2026-12-19 09:01 UTC] " + messages[0].content;
  assert.equal(hooks.before_agent_run({messages,prompt:MESSAGE},ctx).outcome,"pass");
  const ticket = tickets.get("sid");
  assert.equal(ticket.mode,"shared");
  assert.equal(ticket.history[0].prompt,"from-pi");
  assert.ok(await ticket.check(1));
  assert.ok(await ticket.check(2));
  assert.ok(await ticket.finish("answer"));
  const write = hooks.before_message_write({message:{role:"user",runId:"shared:key",content:MESSAGE}},ctx);
  assert.equal(write.message.runId,ctx.runId);
  assert.ok(!JSON.stringify(write).includes(MESSAGE));
  plugin.end(ctx);
  assert.ok(!tickets.has("sid"));
  assert.equal(ticket.history,undefined);
  assert.deepEqual(calls.map(a=>a.action),["open","check","check","finish"]);
  assert.deepEqual(calls[0].data,{endpointKey:"workspace:user",requestKey:ctx.runId,
    runId:ctx.runId,message:MESSAGE,hasExtras:false,skillProtocol:1,inputBudget:240000,contextProtocol:1,proposalProtocol:1});
});

for (const failure of ["provider","run","missing_engine","mixed_history","prompt"]) {
  test("no model authorization for rejected " + failure, async () => {
    const {bind,hooks,context,assemble,tickets,calls,plugin} = fixture();
    await bind();
    const ctx = context();
    const messages = await assemble(ctx);
    if (failure === "missing_engine") await hooks.engine.assemble({...ctx,sessionId:"other"});
    if (failure === "mixed_history") messages.push({role:"user",content:"injected"});
    if (failure === "run") ctx.runId = "other";
    if (failure === "provider") ctx.modelProviderId = "other";
    const gate = hooks.before_agent_run({messages,prompt:failure==="prompt"?"other":MESSAGE},ctx);
    if (failure === "provider") assert.equal(gate.outcome,"block");
    else assert.equal(tickets.get("sid").mode,"stop");
    plugin.end(ctx);
    assert.deepEqual(calls.map(a => a.action),["open","stop"]);
  });
}

function intake(plugin, message=MESSAGE, metadata) {
  const ctx = {channelId:"telegram", sessionKey:TG, conversationId:"telegram:501", accountId:"default"};
  let resumed = 0;
  const sent=[];
  const received = {sessionKey:TG,senderId:"501",from:"telegram:501",messageId:"123",content:message,timestamp:1700000000000};
  if (metadata) received.metadata = metadata;
  assert.ok(plugin.capture(received,ctx,()=>resumed++));
  const event = {sessionKey:TG,sendPolicy:"allow",ctx:{
    MessageSid:"123",SessionKey:TG,ChatType:"direct",AccountId:"default",From:"telegram:501",RawBody:message}};
  const dispatch = () => plugin.telegram(event,{dispatcher:{sendFinalReply:payload=>!!sent.push(payload)}},()=>resumed++);
  return {event,sent,resumed:()=>resumed,dispatch};
}

test("Telegram /once binds original and body separately, rejects quotes and never falls back", async () => {
  const raw = "/once noSend,previewOnly " + MESSAGE;
  const valid = fixture({profile:{...PROFILE,toolProtocol:1}});
  const update = intake(valid.plugin,raw);
  await update.dispatch();
  const data = valid.calls[0].data;
  assert.equal(data.kind,"limitedText");
  assert.equal(data.inputHash,digest(raw));
  assert.equal(data.bodyHash,digest(MESSAGE));
  assert.deepEqual(data.turnLimits,{noSend:true,previewOnly:true});
  assert.equal(update.resumed(),0);
  for (const [text,extra] of [[raw,{ReplyToId:42}],[raw,{IsForwarded:true}],[raw,{MediaPath:"a"}],
      ["/once"],["/once noSend,noSend x"],["/once noSend /status"],["/once unknown x"]]) {
    const {plugin,calls} = fixture();
    const invalid = intake(plugin,text);
    Object.assign(invalid.event.ctx, extra);
    assert.ok((await invalid.dispatch()).handled);
    assert.equal(calls[0].data.kind,"unsupported");
    assert.match(invalid.sent[0].text,/\/once/);
    assert.equal(invalid.resumed(),0);
  }
});

for (const revoked of [true,false]) {
  test("Telegram delivery checks the original Bot, exact answer and current binding, revoked="+revoked, async () => {
    const {plugin,hooks,context,assemble,tickets,calls} = fixture({reject:revoked?"deliver":null});
    const update = intake(plugin);
    await update.dispatch();
    assert.equal(update.resumed(),0);
    const ctx = context(TG);
    const messages = await assemble(ctx);
    hooks.before_agent_run({messages,prompt:MESSAGE},ctx);
    const ticket = tickets.get("sid");
    assert.ok(await ticket.check(1));
    assert.ok(await ticket.finish("allowed"));
    assert.ok(hooks.before_message_write({message:{role:"assistant",content:"allowed"}},ctx).block);
    plugin.end(ctx);
    const {payload} = await plugin.delivery({kind:"final",payload:{text:"allowed"}},TG);
    assert.equal(payload.replyToId,"123");
    assert.equal(payload.text,revoked?UNAVAILABLE:"allowed");
    assert.deepEqual(calls.map(c => c.action),["receive","open","check","finish","deliver"]);
    assert.equal(calls[0].data.inputHash,digest(MESSAGE));
    assert.equal(calls[0].data.receivedAt,1700000000);
    assert.equal(calls.at(-1).data.answerHash,digest("allowed"));
    assert.ok(calls.every(c => c.data.requestKey === "tg:*:501:123" && c.data.routeRef === calls[0].data.routeRef));
  });
}

test("Telegram commands do not enter timeline or agent history, legacy replies cannot start a second chat", async () => {
  const {plugin,calls} = fixture({receive:{mode:"stop",reason:"threads"}});
  const update = intake(plugin,"/threads");
  assert.ok((await update.dispatch()).handled);
  assert.equal(calls[0].data.command,"/threads");
  assert.equal(update.resumed(),0);
  assert.deepEqual(update.sent,[{text:"threads",replyToId:"123"}]);
  const ordinary = fixture({receive:{mode:"legacy"}});
  const legacy = intake(ordinary.plugin);
  await legacy.dispatch();
  assert.equal(legacy.resumed(),0);
  assert.ok(ordinary.plugin.isolated(TG));
});

test("returning to private mode suppresses a late shared run and excludes its delivery records", async () => {
  const {plugin,context,assemble,hooks,bind,client} = fixture();
  await bind();
  const ctx = context();
  const messages = await assemble(ctx);
  hooks.before_agent_run({messages,prompt:MESSAGE},ctx);
  const masked = hooks.before_message_write({message:{role:"user",content:MESSAGE}},ctx).message;
  plugin.end(ctx);
  await plugin.bind({sessionKey:WEB,endpointKey:"workspace:user",turnRef:"private",message:"local",
    client,binding:{key:"telegram:*:501"}});
  assert.equal(plugin.isolated(WEB),false);
  assert.equal(plugin.isolated(WEB,ctx.runId),true);
  const user = {role:"user",content:"private question"};
  const result = await hooks.engine.assemble({...ctx, messages:[user,masked,
    {role:"assistant",runId:ctx.runId,content:"not for replay"}]});
  assert.deepEqual(result.messages,[user]);
});

test("malformed central history and rejected check stop without further calls", async () => {
  const malformed = fixture({open:{...SHARED,history:[{...SHARED.history[0],tool:"private"}]}});
  const options = {scope:{endpointKey:"web",runId:"shared:key",requestKey:"shared:key"},message:MESSAGE,active:()=>true};
  const blocked = await openConversation({client:malformed.client,...options});
  assert.equal(blocked.mode,"stop");
  assert.deepEqual(malformed.calls.map(c=>c.action),["open","stop"]);
  const rejected = fixture({reject:"check"});
  const ticket = await openConversation({client:rejected.client,...options});
  assert.equal(await ticket.check(1),false);
  assert.equal(await ticket.check(2),false);
  assert.equal(await ticket.finish("not released"),false);
  await ticket.stop();
  await ticket.stop();
  assert.deepEqual(rejected.calls.map(c=>c.action),["open","check","stop"]);
});

test("a forged or missing material digest cannot authorize the next request", async () => {
  const skillSystem = "本轮资料";
  const {bind,context,plugin,hooks,calls,assemble,tickets} = fixture({open:{...SHARED,skillSystem}});
  await bind();
  const ctx = context();
  hooks.before_agent_run({messages:await assemble(ctx),prompt:MESSAGE},ctx);
  const ticket = tickets.get("sid");
  assert.equal(await ticket.check(1),false);
  assert.equal(await ticket.check(1,digest("其他技能")),false);
  assert.equal(await ticket.check(1,digest(skillSystem)),true);
  assert.equal(calls.filter(c=>c.action === "check").length,1);
  assert.equal(calls.at(-1).data.loadedHash,digest(skillSystem));
  plugin.end(ctx);
  assert.equal(ticket.skillSystem,undefined);
});

test("pinned plugin completion sees only the shared projection and never falls through to an agent", async () => {
  const seen = [];
  const complete = async args => {
    seen.push(args);
    return {provider:GATEWAY,model:"test",text:"central answer"};
  };
  assert.throws(() => fixture({complete,fallbacks:["other"]}));
  const {plugin,bind,context,hooks,calls} = fixture({complete});
  await bind();
  const ctx = context();
  const result = await plugin.beforeReply({cleanedBody:MESSAGE},ctx,assert.fail);
  assert.deepEqual(result,{handled:true,reply:{text:MARKER}});
  assert.equal(calls.at(-1).data.answer, "central answer");
  assert.deepEqual(calls.map(c => c.action),["open","check","finish"]);
  assert.deepEqual(seen[0].messages.slice(1).map(m => m.content),["from-pi","from-nano",MESSAGE]);
  assert.ok(!seen[0].tools && !seen[0].sessionId && !hooks.engine);
  assert.equal(hooks.before_agent_run({},ctx).outcome,"block");
  assert.equal(hooks.before_agent_run({}, {...ctx,sessionKey:"agent:main:private"}).outcome,"pass");
});

test("pinned plugin replies block changed models and bypass completion for direct business answers", async () => {
  const complete = async () => ({provider:"other",model:"test",text:"unauthorized"});
  const f = fixture({complete});
  await f.bind();
  assert.equal((await f.plugin.beforeReply({cleanedBody:MESSAGE},f.context(),assert.fail)).reply.text,UNAVAILABLE);
  assert.deepEqual(f.calls.map(c => c.action),["open","check","stop"]);
  const direct = fixture({complete:assert.fail,open:{...SHARED,history:[],directReply:"prepare only"}});
  await direct.bind();
  const reply = await direct.plugin.beforeReply({cleanedBody:MESSAGE},direct.context(),assert.fail);
  assert.equal(reply.reply.text, MARKER);
  assert.equal(direct.calls.at(-1).data.answer, "prepare only");
  assert.deepEqual(direct.calls.map(c => c.action),["open","finish"]);
});

test("Telegram switches and delivery controls stay on the central protocol", async () => {
  for (const command of ["/private","/pause","/resume","/threads","/newchat","/use aaaa1234"]) {
    const f = fixture({complete:assert.fail,receive:{mode:"stop",reason:"handled"}});
    const turn = intake(f.plugin,command);
    await turn.dispatch();
    assert.equal(turn.resumed(),0);
    assert.equal(f.calls[0].data.headProtocol,1);
    assert.equal(f.calls[0].data.command,command);
    assert.equal(f.calls[0].data.kind,"command");
  }
});

function runtimeTelegram(options = {}) {
  return fixture({complete:assert.fail,open:{...SHARED,history:[],directReply:"<pending>&"},...options});
}

function nativeStatus(f, overrides={}) {
  const slash = "agent:main:telegram:slash:501";
  const message = {sessionKey:slash,from:"telegram:501",senderId:"501",messageId:"123",
    content:"/status",timestamp:1700000000000,metadata:{originatingChannel:"telegram",originatingTo:"telegram:501"},
    ...overrides.received};
  const context = {sessionKey:slash,accountId:"default",channelId:"telegram",conversationId:"telegram:501",
    ...overrides.context};
  const ctx = {SessionKey:slash,CommandTargetSessionKey:TG,CommandAuthorized:true,CommandSource:"native",
    CommandTurn:{authorized:true,body:"/status",kind:"native",source:"native"},SenderId:"501",MessageSid:"123",
    OriginatingTo:"telegram:501",OriginatingChannel:"telegram",From:"telegram:501",To:"slash:501",
    ChatType:"direct",AccountId:"default",RawBody:"/status",Timestamp:1700000000000,...overrides.input};
  if (!overrides.missing) assert.equal(f.plugin.capture(message,context,assert.fail),message.content === "/status");
  return () => f.plugin.telegram({sessionKey:TG,ctx,sendPolicy:"allow",...overrides.event},
    {dispatcher:{sendFinalReply:assert.fail}},assert.fail);
}

test("native status consumes only the exact slash receipt and replies to its private target once", async () => {
  const log = [];
  const f = runtimeTelegram({info:line=>log.push(line)});
  const send = nativeStatus(f);
  assert.ok((await send()).queuedFinal);
  assert.ok(!(await send()).queuedFinal);
  assert.equal(f.native.length,1);
  assert.equal(f.native[0].replyToId,"123");
  const [receive] = f.calls;
  assert.equal(receive.data.inputHash,digest("/status"));
  assert.equal(receive.data.receivedAt,1700000000);
  assert.ok(f.calls.some(c=>c.action==="present"));
  assert.ok(log.some(line=>line.includes('"stage":"intake"')));
  assert.ok(!log.join("").includes("/status"));
});

test("native status rejects unproven messages before central intake or private delivery", async () => {
  for (const fault of [{missing:true},{input:{CommandAuthorized:false}},{input:{MessageSid:"456"}},
    {input:{CommandTargetSessionKey:"agent:other:telegram:direct:501"}},{input:{SenderId:"502"}},
    {input:{MessageThreadId:7}},{input:{ParentSessionKey:TG}},{input:{RawBody:"/pending"}},
    {input:{CommandTurn:undefined}},{context:{accountId:"other"}},{received:{content:"/pending"}},
    {received:{from:"telegram:502"}},{received:{timestamp:1700000000001}},
    {event:{isTailDispatch:true}},{event:{sendPolicy:"deny"}}]) {
    const f = runtimeTelegram();
    const result = await nativeStatus(f,fault)();
    assert.ok(result.handled && !result.queuedFinal);
    assert.deepEqual([...f.calls,...f.native],[]);
  }
});

const documents = ["csv", "pdf"].map((type,index) => {
  const body = index ? "%PDF-fixture" : "field\nsynthetic-data";
  return {id:"opaque-"+index,filename:"合成."+type,sha256:digest(body),
    contentBase64:Buffer.from(body).toString("base64"),contentType:index ? "application/pdf" : "text/csv; charset=utf-8"};
});

async function documentFixture(t, overrides={}, controlled=false) {
  const directory = await mkdtemp(path.join(tmpdir(),"shared-documents-"));
  t.after(() => rm(directory,{recursive:true,force:true}));
  const saved = [], reads = [];
  let claims = 0;
  const options = {
    profile:{...PROFILE,toolProtocol:1},
    delivery({action},entry,config) {
      if (action === "deliver") return {allowed:true,fileCount:2};
      if (action === "fileClaim") {
        const file = documents[claims++];
        return overrides.claim ? overrides.claim(file,entry,config) : {allowed:true,file};
      }
      return overrides.ack ? overrides.ack(entry) : {allowed:true};
    },
    async save(body,type,subdir,limit,name) {
      const file = path.join(directory,name);
      saved.push({type,subdir,limit,name});
      await writeFile(file,body);
      return {path:file,size:body.length};
    },
    async send(payload) {
      if (!payload.forceDocument) return {messageId:"456",chatId:"501"};
      reads.push(await payload.mediaReadFile(payload.payload.mediaUrl));
      await assert.rejects(payload.mediaReadFile(path.join(directory,"elsewhere")));
      if (overrides.upload) return overrides.upload(payload);
      return {messageId:String(456+reads.length),chatId:"501",accountId:"default",channel:"telegram"};
    },
  };
  return {...(controlled ? fixture(options) : runtimeTelegram({...options, ...overrides.runtime})),directory,saved,reads};
}

for (const controlled of [false,true]) {
  test("shared documents are sent sequentially and ACKed on the original private route, controlled="+controlled, async t => {
    const f = await documentFixture(t,{},controlled);
    const update = intake(f.plugin);
    await update.dispatch();
    const answer = controlled ? "allowed" : "<pending>&";
    if (controlled) {
      const ctx = f.context(TG), messages = await f.assemble(ctx);
      f.hooks.before_agent_run({messages,prompt:MESSAGE},ctx);
      const ticket = f.tickets.get("sid");
      assert.ok(await ticket.check(1));
      assert.ok(await ticket.finish(answer));
      f.plugin.end(ctx);
      for (let i=0;i<2;i++) assert.deepEqual(await f.plugin.delivery({kind:"final",payload:{text:answer}},TG),{cancel:true});
    }
    assert.deepEqual(update.sent,[]);
    assert.deepEqual(f.calls.slice(-6).map(c=>c.action),["deliver","present","fileClaim","fileAck","fileClaim","fileAck"]);
    const {runId,endpointKey,requestKey,routeRef} = f.calls.at(-6).data;
    const scope = {runId,endpointKey,requestKey,routeRef,answerHash:digest(answer)};
    assert.equal(f.native.length,3);
    for (const [i,file] of documents.entries()) {
      assert.deepEqual(f.calls.at(-4+i*2).data,scope);
      assert.deepEqual(f.calls.at(-3+i*2).data,{...scope,fileId:file.id,sha256:file.sha256,messageId:457+i});
      assert.ok(!JSON.stringify(f.calls).includes(file.contentBase64));
      assert.deepEqual(f.reads[i],Buffer.from(file.contentBase64,"base64"));
      const payload = f.native[i+1];
      assert.deepEqual([payload.to,payload.accountId,payload.replyToId,payload.forceDocument],["501","default","123",true]);
      assert.equal(payload.cfg.channels.telegram.retry.attempts,1);
      assert.deepEqual(payload.mediaLocalRoots,[f.directory]);
    }
    assert.deepEqual(f.saved.map(s=>s.type),["text/csv","application/pdf"]);
    assert.deepEqual(await readdir(f.directory),[]);
  });
}

test("a verified JSON draft package stays on the original private route", async t => {
  const body = Buffer.from(JSON.stringify({name:"合成助手"}));
  const draft = {...documents[0], filename:"业务助手.json", contentType:"application/json",
    sha256:digest(body), contentBase64:body.toString("base64")};
  const f = await documentFixture(t, {claim:file => file === documents[0] ? {allowed:true,file:draft} : {allowed:false}});
  await intake(f.plugin).dispatch();
  assert.deepEqual(f.reads,[body]);
  assert.equal(f.saved[0].type,"application/json");
  assert.equal(f.native[1].replyToId,"123");
  assert.equal(f.calls.filter(c => c.action === "fileAck").length,1);
  assert.deepEqual(await readdir(f.directory),[]);
});

test("invalid or revoked file claims never reach staging or Telegram", async t => {
  for (const claim of [
    () => ({allowed:false}),
    (file,entry) => { entry.sessionId = "replaced"; return {allowed:true,file}; },
    (file,entry) => { entry.policy = "deny"; return {allowed:true,file}; },
    (file,entry,config) => { config.channels.telegram.botToken = "102:replacement"; return {allowed:true,file}; },
    ...[{sha256:"0".repeat(64)},{filename:"../outside.csv"},{contentType:"text/html"},{contentType:"image/png"},
      {contentBase64:documents[0].contentBase64+"\n"}].map(change => file => ({allowed:true,file:{...file,...change}})),
  ]) {
    const f = await documentFixture(t,{claim});
    await intake(f.plugin).dispatch();
    assert.equal(f.calls.at(-1).action,"fileClaim");
    assert.equal(f.saved.length,0);
    assert.equal(f.native.length,1);
  }
});

test("navigation and unconfirmed text never release a file", async t => {
  const missing = await documentFixture(t,{runtime:{send:() => ({})}});
  await intake(missing.plugin).dispatch();
  assert.equal(missing.calls.at(-1).action,"deliver");
  assert.equal(missing.native.length,1);
  const brief = await documentFixture(t,{runtime:{open:{...SHARED,history:[],directReply:"长".repeat(3501)}}});
  await intake(brief.plugin).dispatch();
  assert.equal(brief.calls.at(-1).action,"deliver");
  assert.equal(brief.native.length,1);
  assert.match(brief.native[0].text,/网页端/);
  assert.equal(brief.reads.length,0);
});

test("a confirmed file callback survives a later error without repeating an upload", async t => {
  const f = await documentFixture(t,{
    upload(payload) {
      payload.onDeliveryResult({messageId:457,chatId:501});
      throw Error("post-send error");
    },
    claim:() => ({allowed:true,file:documents[0]}),
  });
  await intake(f.plugin).dispatch();
  assert.deepEqual(f.calls.slice(-3).map(c=>c.action),["fileClaim","fileAck","fileClaim"]);
  assert.equal(f.calls.at(-2).data.messageId,457);
  assert.equal(f.native.length,2);
  assert.deepEqual(await readdir(f.directory),[]);
});

test("an uncertain upload or ACK stops the batch and cannot replay the document", async t => {
  for (const changes of [
    {upload:() => {throw Error("connection lost");}}, {upload:() => ({})},
    {upload:() => ({messageId:456,chatId:501})}, {upload:() => ({messageId:457,chatId:502})},
    {upload:() => ({messageId:457,chatId:501,accountId:"other"})},
    {upload:payload => { payload.onDeliveryResult({messageId:457,chatId:501}); return {messageId:458,chatId:501}; }},
    {ack:() => ({allowed:false})}, {ack:() => {throw Error("connection lost");}},
  ]) {
    const f = await documentFixture(t,changes), turn = intake(f.plugin);
    assert.equal((await turn.dispatch()).queuedFinal,true);
    assert.equal(f.calls.at(-1).action,changes.ack ? "fileAck" : "fileClaim");
    assert.equal((await turn.dispatch()).queuedFinal,false);
    assert.equal(f.native.length,2);
    assert.deepEqual(await readdir(f.directory),[]);
  }
});

test("Telegram emphasis preserves escaped content, original receipt and ambiguous literals", async () => {
  for (const [answer, expected = answer] of [
    ["**树**和**<i>&**。\n**3** 条", "<b>树</b>和<b>&lt;i&gt;&amp;</b>。\n<b>3</b> 条"],
    ["**unfinished"], ["***literal***"], ["x **a * b**"], ["`**example**`"], ["\\**escaped**"],
    ["**value**" + "a".repeat(3491)],
  ]) {
    const f = runtimeTelegram({open:{...SHARED,history:[],directReply:answer}});
    await intake(f.plugin).dispatch();
    assert.equal(f.native.length, 1);
    assert.equal(f.native[0].text, expected);
    assert.equal(f.calls.at(-1).action, "present");
    assert.equal(f.calls.at(-1).data.complete, true);
    assert.equal(f.calls.at(-1).data.answerHash, createHash("sha256").update(answer).digest("hex"));
  }
});

test("runtime Telegram uses one receipt-bound private reply in automatic and explicit modes", async () => {
  for (const explicit of [true,false]) for (const reject of [null, "deliver"]) {
    const f = runtimeTelegram({reject});
    const turn = intake(f.plugin);
    Object.assign(turn.event, {runId:"dispatch-1",suppressUserDelivery:explicit,
      sourceReplyDeliveryMode:explicit ? "message_tool_only" : "auto"});
    assert.deepEqual(await turn.dispatch(),{handled:true,queuedFinal:true,counts:{tool:0,block:0,final:1}});
    assert.deepEqual(turn.sent,[]);
    assert.equal(f.native.length,1);
    const {text,payload,to,accountId,replyToId,cfg} = f.native[0];
    assert.deepEqual([to,accountId,replyToId],["501","default","123"]);
    assert.equal(cfg.channels.telegram.retry.attempts,1);
    assert.equal(text,reject ? UNAVAILABLE : "&lt;pending&gt;&amp;");
    assert.deepEqual(payload,{text});
    assert.deepEqual(f.calls.map(c => c.action),["receive","open","finish","deliver",...(reject ? [] : ["present"])]);
    if (!reject) {
      const presented = f.calls.at(-1).data;
      assert.deepEqual(presented.messageIds,[456]);
      assert.equal(presented.complete,true);
      assert.equal(f.calls.at(-2).data.presentationVersion,3);
      assert.equal("partCount" in f.calls.at(-2).data,false);
      // A legacy central response carries no display proof.
      assert.equal(presented.presentationVersion,2);
      assert.equal(presented.partCount,1);
      assert.equal(presented.answerHash, f.calls.at(-2).data.answerHash);
    }
    assert.equal(turn.resumed(),0);
    assert.equal((await turn.dispatch()).queuedFinal,false);
    assert.equal(f.native.length,1);
  }
});

test("explicit Telegram replies respect suppression, route, parent, reset and current send policy", async () => {
  for (const change of [
    {sendPolicy:"deny"},{isTailDispatch:true},{sourceReplyDeliveryMode:"auto"},
    {originatingThreadId:12},{shouldRouteToOriginating:true,originatingChannel:"other"},
    {parent:true},{beforeSend:e=>e.sessionId="reset"},{beforeSend:e=>e.policy="deny"},
  ]) {
    const f = runtimeTelegram(change);
    const turn = intake(f.plugin);
    Object.assign(turn.event,{suppressUserDelivery:true,sourceReplyDeliveryMode:"message_tool_only"},change);
    if (change.parent) turn.event.ctx.ModelParentSessionKey="parent";
    assert.equal((await turn.dispatch()).queuedFinal,false);
    assert.deepEqual([f.native,turn.sent],[[],[]]);
  }
});

test("missing or misrouted Telegram receipts never authorize a second transport", async () => {
  for (const send of [()=>{throw Error("unknown");},()=>({chatId:"502",messageId:456}),
      ()=>({chatId:"501",messageId:0}),()=>({chatId:"501",accountId:"other",messageId:456})]) {
    const f = runtimeTelegram({send});
    const turn = intake(f.plugin);
    assert.equal((await turn.dispatch()).queuedFinal,false);
    assert.equal(f.native.length,1);
    assert.deepEqual(turn.sent,[]);
    assert.equal(f.calls.some(c => c.action === "present"), false);
  }
});
test("shared rejection is diagnostic only, while a native receipt outranks a subsequent error", async () => {
  for (const confirmed of [false, true]) {
    const f = runtimeTelegram({send(payload) {
      if (confirmed) payload.onDeliveryResult({messageId:456,chatId:"501"});
      throw Object.assign(new Error("refused"), {error_code:403});
    }});
    const turn = intake(f.plugin);
    assert.equal((await turn.dispatch()).queuedFinal, confirmed);
    assert.equal(f.native.length,1);
    assert.deepEqual(f.calls.map(c => c.action),["receive","open","finish","deliver","present"]);
    const report = f.calls.at(-1).data;
    assert.equal(report.complete,confirmed);
    assert.deepEqual(report.messageIds,confirmed ? [456] : []);
    assert.equal(report.deliveryState,confirmed ? undefined : "failed");
    assert.equal(report.answerHash,f.calls.at(-2).data.answerHash);
  }
});
test("shared native quote passes only a consistent same-chat message number, never quoted content", async () => {
  for (const [extra, expected] of [
    [{}, "text"], [{ReplyToIsExternal:true}, "unsupported"], [{ForwardedFrom:"other"}, "unsupported"],
    [{ReplyToIdFull:"77"}, "unsupported"], [{ReplyToId:"124"}, "unsupported"],
  ]) {
    const f = runtimeTelegram();
    const turn = intake(f.plugin);
    Object.assign(turn.event.ctx, {ReplyToId:"110", ReplyToBody:"untrusted quote"}, extra);
    await turn.dispatch();
    const receipt = f.calls[0].data;
    assert.equal(receipt.kind, expected);
    assert.equal(receipt.replyTo, expected === "text" ? 110 : undefined);
    assert.ok(!JSON.stringify(f.calls).includes("untrusted quote"));
  }
});
test("recompute the byte budget before projecting shared input", async () => {
  for (const projection of [{inputBytes:1}, {skillSystem:"雪".repeat(80001)},
      {history:[{prompt:"云".repeat(20000),answer:"雨".repeat(20000)},{prompt:"云".repeat(20000),answer:"雨".repeat(20000)}]}]) {
    const actions=[];
    const client={async callTool(_name, {action}) {
      actions.push(action);
      return action==="open" ? {...SHARED,...projection} : {allowed:true};
    }};
    const result=await openConversation({client,scope:{},message:MESSAGE,active:()=>true});
    assert.equal(result.mode,"stop");
    assert.deepEqual(actions,["open","stop"]);
  }
});

test("shared presentation recovery retries only an unchanged confirmed receipt", async () => {
  for (const mode of ["lost", "offline", "revoked", "declined"]) {
    let attempts = 0;
    const f = runtimeTelegram({present(entry) {
      attempts++;
      if (mode === "declined") return {allowed:false};
      if (mode === "revoked") entry.policy = "deny";
      if (attempts === 1 || mode === "offline") throw Error("receipt transport");
      return {allowed:true};
    }});
    const turn = intake(f.plugin);
    Object.assign(turn.event, {runId:"dispatch-1",suppressUserDelivery:false,sourceReplyDeliveryMode:"auto"});
    assert.equal((await turn.dispatch()).queuedFinal, true);
    assert.equal(f.native.length, 1);
    assert.equal(attempts, ["lost","offline"].includes(mode) ? 2 : 1);
    const receipts = f.calls.filter(c => c.action === "present");
    assert.deepEqual(receipts.at(-1), receipts[0]);
    assert.deepEqual(receipts[0].data.messageIds, [456]);
    assert.deepEqual(f.calls.filter(c => c.action !== "present").map(c => c.action),
      ["receive", "open", "finish", "deliver"]);
  }
});

test("parseProposalSentinel parses only strict single-line structured JSON envelopes", () => {
  assert.deepEqual(
    parseProposalSentinel('[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{"title_keyword":"验收样本甲"}}]]'),
    { action: "oa_pending_lookup", arguments: { title_keyword: "验收样本甲" } },
  );
  assert.deepEqual(
    parseProposalSentinel('  [[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup"}]]\n'),
    { action: "oa_pending_lookup", arguments: {} },
  );
  for (const invalid of [
    "普通回复，不含协议标记",
    '前缀文字 [[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{}}]]',
    '[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{}}]] 后缀文字',
    '[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{},"extra":1}]]',
    '[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":"bad"}]]',
    '[[AGENTBRIDGE_PROPOSE:not-json]]',
    `[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{"k":"${"x".repeat(4200)}"}}]]`,
  ]) {
    assert.equal(parseProposalSentinel(invalid), null);
  }
});

test("pinned runtimeReply executes single-step sentinel proposal (direct & synthesize) and rejects abuse", async () => {
  const proposals = {
    version: 1,
    toolName: "agentbridge_propose_action",
    promptHint: '[[AGENTBRIDGE_PROPOSE:{"action":"<动作>","arguments":{...}}]]',
    actions: [
      { action: "oa_pending_lookup", effect: "read" },
      { action: "taihua_log_query", effect: "read" },
    ],
  };

  // 1. Direct resolution: 1 model call -> propose -> rotated S2 -> finish(directReply).
  const seenDirect = [];
  const fDirect = fixture({
    open: { ...SHARED, proposals },
    complete: async args => {
      seenDirect.push(args);
      return {
        provider: GATEWAY,
        model: "test",
        text: '[[AGENTBRIDGE_PROPOSE:{"action":"oa_pending_lookup","arguments":{"title_keyword":"验收样本甲"}}]]',
      };
    },
    propose: data => {
      assert.equal(data.snapshotId, "snapshot");
      assert.deepEqual(data.proposal, { action: "oa_pending_lookup", arguments: { title_keyword: "验收样本甲" } });
      return { mode: "direct", turnId: "turn", snapshotId: "snapshot-2", directReply: "已查完：0 项匹配，未建卡。" };
    },
  });
  await fDirect.bind();
  const resDirect = await fDirect.plugin.beforeReply({ cleanedBody: MESSAGE }, fDirect.context(), assert.fail);
  assert.equal(resDirect.reply.text, MARKER);
  assert.equal(fDirect.calls.at(-1).data.answer, "已查完：0 项匹配，未建卡。");
  assert.equal(seenDirect.length, 1);
  assert.ok(seenDirect[0].messages[0].content.includes("[[AGENTBRIDGE_PROPOSE:"));
  assert.deepEqual(fDirect.calls.map(c => c.action), ["open", "check", "propose", "finish"]);
  assert.equal(fDirect.calls[3].data.snapshotId, "snapshot-2");

  // 2. Synthesize resolution: propose -> rotated S2 + skillSystem -> check(2, loadedHash) -> tool-free synth -> finish.
  const synthSystem = "中央核准日志证据：蓝湾资料";
  const synthBytes = 2048 + Buffer.byteLength(MESSAGE) + Buffer.byteLength(synthSystem);
  const seenSynth = [];
  const fSynth = fixture({
    open: { ...SHARED, proposals },
    complete: async args => {
      seenSynth.push(args);
      if (seenSynth.length === 1) {
        return {
          provider: GATEWAY,
          model: "test",
          text: '[[AGENTBRIDGE_PROPOSE:{"action":"taihua_log_query","arguments":{"date":"2026-08-30","purpose":"review"}}]]',
        };
      }
      return { provider: GATEWAY, model: "test", text: "总结：已完成蓝湾资料整理。" };
    },
    propose: () => ({
      mode: "synthesize",
      turnId: "turn",
      snapshotId: "snapshot-2",
      history: [],
      skillSystem: synthSystem,
      inputBytes: synthBytes,
      streamable: false,
    }),
  });
  await fSynth.bind();
  const resSynth = await fSynth.plugin.beforeReply({ cleanedBody: MESSAGE }, fSynth.context(), assert.fail);
  assert.equal(resSynth.reply.text, MARKER);
  assert.equal(fSynth.calls.at(-1).data.answer, "总结：已完成蓝湾资料整理。");
  assert.equal(seenSynth.length, 2);
  assert.equal(seenSynth[1].messages[0].content, synthSystem);
  assert.deepEqual(fSynth.calls.map(c => c.action), ["open", "check", "propose", "check", "finish"]);
  assert.equal(fSynth.calls[3].data.attempt, 2);
  assert.equal(fSynth.calls[3].data.snapshotId, "snapshot-2");
  assert.equal(fSynth.calls[3].data.loadedHash, digest(synthSystem));
  assert.equal(fSynth.calls[4].data.snapshotId, "snapshot-2");

  // 3. Unoffered action OR unchanged snapshot OR second sentinel during synthesis MUST stop cleanly!
  const fUnauthorized = fixture({
    open: { ...SHARED, proposals },
    complete: async () => ({
      provider: GATEWAY,
      model: "test",
      text: '[[AGENTBRIDGE_PROPOSE:{"action":"authorize","arguments":{}}]]',
    }),
  });
  await fUnauthorized.bind();
  assert.equal((await fUnauthorized.plugin.beforeReply({ cleanedBody: MESSAGE }, fUnauthorized.context(), assert.fail)).reply.text, UNAVAILABLE);
  assert.deepEqual(fUnauthorized.calls.map(c => c.action), ["open", "check", "stop"]);

  const fLoop = fixture({
    open: { ...SHARED, proposals },
    complete: async () => ({
      provider: GATEWAY,
      model: "test",
      text: '[[AGENTBRIDGE_PROPOSE:{"action":"taihua_log_query","arguments":{}}]]',
    }),
    propose: () => ({
      mode: "synthesize",
      turnId: "turn",
      snapshotId: "snapshot-2",
      history: [],
      skillSystem: synthSystem,
      inputBytes: synthBytes,
    }),
  });
  await fLoop.bind();
  assert.equal((await fLoop.plugin.beforeReply({ cleanedBody: MESSAGE }, fLoop.context(), assert.fail)).reply.text, UNAVAILABLE);
  assert.deepEqual(fLoop.calls.map(c => c.action), ["open", "check", "propose", "check", "stop"]);
});

test("only centrally enabled, pinned Chat routes negotiate native tool sessions on Web and Telegram", async () => {
  const profile = {...PROFILE,toolProtocol:1};
  const open = { ...SHARED, history:[], streamable:false, toolSession:{
    version:1, step:1, system:"system", prompt:MESSAGE, history:[], groups:[], catalogRevision:"1",
    tools:[{name:"lookup",description:"search",parameters:{type:"object"}}],
  }};
  for (const key of [WEB,TG]) {
    const f = fixture({profile,open});
    if (key === WEB) await f.bind();
    else await intake(f.plugin).dispatch();
    const ctx = f.context(key);
    const messages = await f.assemble(ctx);
    assert.deepEqual(messages,[]);
    assert.equal(f.hooks.before_agent_run({messages,prompt:MESSAGE},ctx).outcome,"pass");
    const data = f.calls.find(c => c.action === "open").data;
    assert.deepEqual(data.toolRoute,{model:GATEWAY+"/test",protocol:"chat",mode:"nativeStep"});
    assert.equal(data.toolProtocol,1);
    const ticket = f.tickets.get("sid");
    assert.equal(typeof ticket.nativeReply,"function");
    f.plugin.end(ctx);
    assert.equal(ticket.nativeReply,undefined);
  }
  for (const options of [{open},{profile,open,complete:assert.fail}]) {
    const f = fixture(options);
    await f.bind();
    const result = await f.plugin.beforeReply({cleanedBody:MESSAGE},f.context(),assert.fail);
    assert.equal(result.reply.text,UNAVAILABLE);
    assert.equal(f.calls[0].data.toolProtocol,undefined);
    assert.equal(f.calls[0].data.toolRoute,undefined);
    assert.deepEqual(f.calls.map(c => c.action),["open","stop"]);
  }
});

test('a different Web run or non-user trigger cannot consume a pending Gateway reply', async () => {
  const f = fixture({ complete: async () => ({ provider: GATEWAY, model: 'test', text: 'approved' }) });
  await f.bind();
  for (const extra of [{ runId: 'unrelated' }, { trigger: 'heartbeat' }]) {
    const reply = await f.plugin.beforeReply({ cleanedBody: MESSAGE }, { ...f.context(), ...extra }, assert.fail);
    assert.equal(reply.reply.text, UNAVAILABLE);
    assert.deepEqual(f.calls, []);
  }
  const reply = await f.plugin.beforeReply({ cleanedBody: MESSAGE },
    { sessionKey: WEB, sessionId: 'sid', trigger: 'user' }, assert.fail);
  assert.equal(reply.reply.text, MARKER);
  assert.equal(f.calls.at(-1).data.answer, "approved");
});

test("private navigation asks Central to validate the real command and quoted receipt, never the local queue", async () => {
  for (const message of ["/pending", "/agentbridge pending", "/continue", "/stop", "/cancel", "/status",
    "/agentbridge status", "/agentbridge", "1", "汇总今天工作，顺便查故障维修"]) {
    const f = fixture({complete:assert.fail, receive:{mode:"stop", reason:"handled"}});
    const turn = intake(f.plugin, message);
    turn.event.ctx.ReplyToId = "44";
    await turn.dispatch();
    assert.equal(turn.resumed(), 0);
    assert.equal(f.calls[0].data.kind, "text");
    assert.equal(f.calls[0].data.inputHash, digest(message));
    assert.equal(f.calls[0].data.replyTo, 44);
    assert.equal(f.calls.length, 1);
  }
  for (const message of ["/pending other", "/continue 1", "/stop@foreign", "/admin"]) {
    const f = fixture({complete:assert.fail, receive:{mode:"stop"}});
    await intake(f.plugin, message).dispatch();
    assert.equal(f.calls[0].data.kind, "unsupported");
  }
});

test("shared text and WebP files require explicit extended-media admission before reading bytes", async () => {
  const {sharedUpload} = await import("../lib/conversation-media.js");
  const mediaPath = "/synthetic/opaque";
  for (const mediaType of ["text/plain","application/json","text/html","image/webp","text/csv"]) {
    const event = {metadata:{mediaPath,mediaType}};
    const upload = sharedUpload(event, {MediaPath:mediaPath}, 10);
    assert.equal(upload.intent.extendedMedia, true);
    assert.equal(upload.intent.kind, "media");
    assert.equal(sharedUpload(event,{MediaPath:mediaPath,ReplyToId:1},10), undefined);
    assert.equal(sharedUpload(event,{MediaPath:mediaPath+"-changed"},10), undefined);
  }
  const event = {metadata:{mediaPath,mediaType:"application/octet-stream"}};
  assert.equal(sharedUpload(event,{MediaPath:mediaPath},10), undefined);
});

test("Telegram reconciles a lost finish only with the original versioned answer proof", async () => {
  for (const mode of ["finish", "deliver", "timeout", "offline", "revoked", "stale", "wrong-version", "no-proof", "present"]) {
    const logs = [], lost = ["finish","no-proof"].includes(mode);
    let reads = 0;
    const f = runtimeTelegram({
      info: msg => logs.push(msg),
      finish() {
        if (lost) throw Error("lost finish");
        return {allowed:true};
      },
      delivery({action, data}) {
        assert.equal(action, "deliver");
        assert.equal(data.answerHash, digest("<pending>&"));
        reads++;
        if (mode === "offline" || (mode === "deliver" && reads === 1)) throw Error("lost");
        if (mode === "timeout" && reads === 1) throw new DOMException("deadline", "TimeoutError");
        if (mode === "no-proof") return {allowed:true};
        if (mode === "stale" && reads === 1) throw Error("lost");
        return {allowed: !["revoked","stale"].includes(mode),presentationVersion:2,
          partCount:mode === "wrong-version" ? 2 : 1};
      },
      present: () => ({allowed:mode !== "present"}),
    });
    await intake(f.plugin).dispatch();
    const success = ["finish","deliver","timeout","present"].includes(mode);
    assert.equal(f.native.length, 1, mode);
    assert.equal(f.native[0].text, success ? "&lt;pending&gt;&amp;" : UNAVAILABLE, mode);
    assert.equal(f.calls.filter(c=>c.action === "finish").length, 1);
    assert.equal(reads, ["finish","deliver","timeout","offline","stale"].includes(mode) ? 2 : 1);
    const proofs = f.calls.filter(c=>c.action === "deliver");
    assert.deepEqual(proofs[0],proofs.at(-1));
    assert.equal(f.calls.filter(c=>c.action === "present").length, Number(success));
    const entries = logs.filter(s=>s.startsWith("AgentBridge shared Telegram ")).map(s=>JSON.parse(s.slice(s.indexOf("{"))));
    assert.equal(new Set(entries.map(e=>e.trace)).size,1);
    assert.ok(entries.every(e=>Number.isInteger(e.elapsedMs) && e.elapsedMs >= 0));
    assert.ok(!JSON.stringify(entries).includes("pending"));
    assert.equal(entries.at(-1).status, mode === "present" ? "unconfirmed" : success ? "confirmed" : "notice");
  }
});

test("private display binds escaped fragments, tails, and every receipt; no send retry", async () => {
  const answer = "&".repeat(699) + "1234😀<>";
  const tails = ["第2项：需要本人登录。", "第3项：请到工作台确认。"];
  const displayHash = digest([answer, ...tails].join("\n\n"));
  for (const fault of [null, "hash", "count", "lost", "duplicate", "declined", "revoked", "replaced"]) {
    let n = 0;
    const f = runtimeTelegram({
      open:{...SHARED,history:[],directReply:answer},
      delivery({action,data}) {
        assert.equal(action,"deliver");
        assert.equal(data.answerHash,digest(answer));
        assert.equal(data.presentationVersion,3);
        assert.equal("partCount" in data,false);
        if (n && fault === "revoked") return {allowed:false};
        if (n && fault === "replaced") return {allowed:true, presentationVersion:3, tails:[], partCount:2,
          displayHash:digest(answer)};
        return {allowed:true, presentationVersion:3, tails, partCount:fault === "count" ? 1 : 2,
          displayHash:fault === "hash" ? digest(answer) : displayHash};
      },
      send() {
        n++;
        if (n === 2 && fault === "lost") throw Error("unknown");
        return {messageId:fault === "duplicate" ? 456 : 455+n,chatId:501};
      },
      present: () => ({allowed:fault !== "declined"}),
    });
    await intake(f.plugin).dispatch();
    const proofs = f.calls.filter(c=>c.action==="present").map(c=>c.data);
    if (fault === "count" || fault === "hash") {
      assert.deepEqual(f.native.map(p=>p.text),[UNAVAILABLE]);
      assert.equal(proofs.length,0);
      continue;
    }
    assert.ok(f.native.every(p=>p.replyToId==="123"));
    assert.equal(proofs[0].deliveryState,"partial");
    assert.deepEqual(proofs[0].messageIds,[456]);
    if (["revoked", "replaced"].includes(fault)) {
      assert.deepEqual(f.native.map(p=>p.text),["&amp;".repeat(699)+"1234"]);
      assert.equal(proofs.length,1);
      continue;
    }
    assert.deepEqual(f.native.map(p=>p.text),["&amp;".repeat(699)+"1234",["😀&lt;&gt;",...tails].join("\n\n")]);
    assert.equal(proofs.length,["lost","duplicate"].includes(fault) ? 1 : 2);
    for (const p of proofs) {
      assert.equal(p.answerHash,digest(answer));
      assert.equal(p.displayHash,displayHash);
      assert.equal(p.presentationVersion,3);
      assert.equal(p.partCount,2);
      if (p.complete) assert.deepEqual(p.messageIds,[456,457]);
    }
  }
});

test("shared photo may reply to a verified message without importing its body", async () => {
  for (const [extra,kind] of [[{}, "media"], [{ForwardedFrom:"someone"}, "unsupported"],
      [{ReplyToIdFull:"111"},"unsupported"], [{ReplyToIsExternal:true},"unsupported"]]) {
    const f = runtimeTelegram({receive:{mode:"stop"}});
    const mediaPath = "/synthetic/reply.png";
    const turn = intake(f.plugin, "核对附图", {mediaType:"image/png", mediaPath});
    Object.assign(turn.event.ctx, {MediaPath:mediaPath, ReplyToId:"110", ReplyToBody:"/stop"}, extra);
    await turn.dispatch();
    const data = f.calls[0].data;
    assert.equal(data.kind,kind);
    assert.equal(data.replyTo,kind === "media" ? 110 : undefined);
    assert.ok(!JSON.stringify(f.calls).includes("/stop"));
  }
});


test("a stopped model aborts a blocked preview and never settles an answer", {timeout: 1000}, async () => {
  const calls = [];
  const job = runNativeSession({
    request: {proof: {step: 1}, allowed: new Set(), body: {}},
    scope: {endpointKey: "workspace:test"}, active: () => true,
    async call(action, data, timeout, signal) {
      calls.push(action);
      if (action === "check") return {allowed: true};
      return new Promise((resolve, reject) => signal.addEventListener("abort", () => {
        calls.push("abort");
        reject(new Error("aborted"));
      }, {once: true}));
    },
    async send(body, allowed, check, preview) {
      await check();
      preview("暂存内容");
      throw new Error("model stopped");
    },
  });
  await assert.rejects(job, /model stopped/);
  assert.deepEqual(calls, ["check", "provisional", "abort"]);
});


test("Web liveness carries the original turn and snapshot, stop aborts the ticket once", async () => {
  const calls = [];
  const client = { async callTool(name, {action, data}) {
    calls.push({action, data});
    if (action === "open") return SHARED;
    return {running: action === "generationStatus"};
  }};
  const scope = {endpointKey:"workspace:user", runId:"shared:key", requestKey:"shared:key"};
  const ticket = await openConversation({client, scope, message:MESSAGE, active:() => true});
  assert.equal(await ticket.generationStatus(ticket.generationSignal), true);
  assert.deepEqual(calls[1].data, {...scope, turnId:SHARED.turnId, snapshotId:SHARED.snapshotId});
  await ticket.stop();
  await ticket.stop();
  assert.equal(ticket.generationSignal.aborted, true);
  assert.deepEqual(calls.map(c => c.action), ["open", "generationStatus", "stop"]);
});


test("private OA directions use the central display hash and retain the original answer receipt", async () => {
  const answer = "请在私聊中确认。";
  const guidance = "仅可在工作台原会话确认。";
  const f = runtimeTelegram({
    open:{...SHARED,history:[],directReply:answer},
    delivery({data}) {
      assert.equal(data.answerHash, digest(answer));
      return {allowed:true, presentationVersion:3, tails:[guidance], tailsOnly:true,
        partCount:1, displayHash:digest(guidance)};
    },
    send: () => ({messageId:456,chatId:501}),
    present: () => ({allowed:true}),
  });
  await intake(f.plugin).dispatch();
  assert.deepEqual(f.native.map(p => p.text), [guidance]);
  const receipt = f.calls.find(c => c.action === "present").data;
  assert.equal(receipt.answerHash, digest(answer));
  assert.equal(receipt.displayHash, digest(guidance));
});

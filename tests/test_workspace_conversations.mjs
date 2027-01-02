import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {createConversations, conversationSelection, linkedTask, publicCommand} from "../agentbridge/workspace/static/workspace_conversations.mjs";
import {createComposer} from "../agentbridge/workspace/static/workspace_forms.mjs";
import {createLifecycle} from "../agentbridge/workspace/static/workspace_lifecycle.mjs";
import {createWorkspaceRequests} from "../agentbridge/workspace/static/workspace_request.mjs";
import {createChatStream} from "../agentbridge/workspace/static/workspace_stream.mjs";
import {createChatProgress} from "../agentbridge/workspace/static/workspace_progress.mjs";
import {replyHostLabel} from "../agentbridge/workspace/static/workspace_hosts.mjs";
import {createSkillPicker, createSkillLibrary} from "../agentbridge/workspace/static/workspace_skill_choice.mjs";
import {createLegacyTimeline} from "../agentbridge/workspace/static/workspace_legacy_timeline.mjs";
import {createObservers} from "../agentbridge/workspace/static/workspace_observers.mjs";
import {createDocument, descendants} from "./workspace_dom_fixture.mjs";

const endpoints = [
  {id:"p", instanceId:"pi1", hostType:"pi", channel:"web", label:"Pi · 网页"},
  {id:"n", instanceId:"nano1", hostType:"nanobot", channel:"web", label:"NanoBot · 网页"},
  {id:"tg", instanceId:"nano1", hostType:"nanobot", channel:"telegram", label:"NanoBot · Telegram", activeId:"a"},
];
const active = {
  revision:7, activeId:"a", endpoints,
  conversations:[
    {id:"a", title:"跨端", endpointIds:["p","n","tg"], available:true},
    {id:"b", title:"网页", endpointIds:["p"], available:true},
  ],
  messages:[
    {...endpoints[2], seq:1, role:"user", text:"跨端提问"},
    {...endpoints[2], seq:2, role:"assistant", text:"跨端回答"},
    {...endpoints[0], seq:3, role:"user", text:"切回网页"},
  ],
};

async function fixture(data = active) {
  const document = createDocument(), elements = new Map();
  const $ = selector => {
    if (!elements.has(selector)) elements.set(selector, document.createElement("div"));
    return elements.get(selector);
  };
  if (data.capabilities?.unified || data.capabilities?.directory) {
    $("#thread-directory").querySelector = () => null;
    $("#thread-rename").querySelector = () => document.createElement("span");
    $("#thread-query").value = "";
  }
  const input = $("#chat-form textarea[name='message']");
  input.value = "";
  $("#chat-form").elements = {message:input};
  const panel = $("#conversation-panel");
  panel.showModal = () => { panel.open = true; };
  panel.close = () => { panel.open = false; };
  const scope = createLifecycle().scope();
  const state = {account:{}, hostChanging:null, hostChoices:{default_instance_id:"pi1"}, composerAttachments:[],
    localMessages:new Map(), liveMessages:new Map(), activeStreams:new Map()};
  const f = {document, $, input, scope, state, panel, data, reads:0, posts:[], reloads:[], warnings:[], approvals:[],
    views:[], details:[], sends:[]};
  const ui = createConversations({document, $, state, getScope:() => scope, scrollChat(){},
    switchView:view => f.views.push(view), loadTaskDetail:id => f.details.push(id),
    executeChatMessage:(...args) => f.sends.push(args),
    toast:text => f.warnings.push(text), confirm:() => f.approvals.shift(),
    messageElement: message => {
      const article = document.createElement("article");
      if (message.role === "assistant") article.append(replyHostLabel(document, message));
      article.append(Object.assign(document.createElement("div"), {textContent:[message.text, message.sourceLabel].join(" ")}));
      return article;
    },
    api:async (path, options) => {
      assert.equal(path, "/api/conversations");
      if (options.method === "POST") {
        assert.ok(options.csrf);
        f.posts.push(options.body);
        if (f.postError) throw f.postError;
        if (f.respond) return f.respond(options.body);
      } else {
        f.reads++;
        f.onRead?.();
      }
      return f.data;
    },
    reload:switching => f.reloads.push(switching),
  });
  ui.reset();
  const previous = globalThis.addEventListener;
  globalThis.addEventListener ??= () => {};
  try { ui.bind(); }
  finally {
    if (previous) globalThis.addEventListener = previous;
    else delete globalThis.addEventListener;
  }
  await ui.load(scope);
  ui.sync();
  return Object.assign(f, {ui, open:$("#conversation-open").events.click,
    action:label => descendants($("#conversation-list")).find(node => node.tag === "button" && node.textContent === label),
  });
}

test("create selects the current web endpoint and only explicitly checked additional members", async () => {
  const f = await fixture({revision:0, activeId:null, endpoints, conversations:[], messages:[]});
  await f.open();
  assert.equal(f.panel.open, true);
  const inputs = descendants(f.$("#conversation-endpoints")).filter(node => node.tag === "input");
  assert.deepEqual(inputs.map(item => [item.value,item.checked,item.disabled]), [
    ["p",true,true], ["n",false,false], ["tg",false,false],
  ]);
  inputs[1].checked = inputs[2].checked = true;
  f.$("#conversation-title").value = "   ";
  const submit = () => f.$("#conversation-create").events.submit({preventDefault() {}});
  await submit();
  assert.equal(f.posts.length, 0);
  f.$("#conversation-title").value = "  共享  ";
  f.input.value = "未发送的私有草稿";
  f.approvals.push(false, true);
  await submit();
  assert.equal(f.posts.length, 0);
  await submit();
  assert.deepEqual(f.posts, [{action:"create", title:"共享", expectedRevision:0, endpointIds:["p","n","tg"]}]);
  assert.deepEqual(f.reloads, [true]);
});

test("web switching never offers a private fallback; global clear and close require confirmation", async () => {
  const f = await fixture();
  await f.open();
  assert.match(f.$("#conversation-list").textContent, /NanoBot · Telegram（使用中）/);
  for (const [label, action, conversationId] of [
    ["进入会话","select","b"], ["清空记录","clear","a"], ["永久关闭","close","a"],
  ]) {
    const button = f.action(label);
    if (["clear","close"].includes(action)) {
      f.approvals.push(false, true);
      await button.events.click();
      assert.equal(f.posts.length, 0);
    }
    await button.events.click();
    assert.deepEqual(f.posts.pop(), {action, conversationId, expectedRevision:7});
  }
  assert.deepEqual(f.reloads, [true,false,true]);
  assert.equal(f.action("网页退出共享"),undefined);
});

test("Telegram-only conversations are visible but cannot be selected from a web host", async () => {
  const f = await fixture({...active, revision:0, activeId:null, messages:[],
    conversations:[{id:"tg-only", title:"私聊", endpointIds:["tg"], available:true}]});
  await f.open();
  assert.equal(f.action("仅 Telegram").disabled, true);
  f.approvals.push(true);
  await f.action("永久关闭").events.click();
  assert.deepEqual(f.posts, [{action:"close", conversationId:"tg-only", expectedRevision:0}]);
  assert.deepEqual(f.reloads, [false]);
});

test("missing default web member blocks sending but permits navigation; revoked membership also removes history", async () => {
  const f = await fixture();
  f.state.hostChoices.default_instance_id = "other";
  f.ui.sync();
  assert.equal(f.$("#chat-form").inert, false, "the host selector must remain operable");
  assert.equal(f.$("#chat-form .send-button").disabled, true);
  f.input.value = "未发出的草稿";
  const composer = createComposer({state:f.state, executeChatMessage:assert.fail});
  await composer.sendChat({preventDefault(){},currentTarget:f.$("#chat-form")});
  assert.equal(f.input.value, "未发出的草稿");
  assert.match(f.$("#conversation-notice").textContent, /未加入/);
  await f.open();
  assert.equal(f.action("请先切换宿主").disabled, true);
  assert.equal(f.$("#conversation-create").hidden, true);
  assert.equal(f.action("网页退出共享"),undefined);
  f.panel.close();
  f.state.hostChoices.default_instance_id = "pi1";
  f.ui.sync();
  assert.equal(f.$("#chat-form .send-button").disabled, false);
  f.data = {...active, conversations:active.conversations.map(item => ({...item, available:false}))};
  await f.ui.refresh();
  assert.equal(f.$("#chat-messages").textContent, "");
  assert.equal(f.$("#chat-form .send-button").disabled, true);
  assert.match(f.$("#conversation-notice").textContent, /失效/);
});

test("changing the web host revalidates the same shared cursor and keeps old replies and unsent text", async () => {
  const source = readFileSync(new URL("../agentbridge/workspace/static/workspace.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function changeDefaultHost("), source.indexOf("async function enterWorkspace("));
  const task = {taskId:"original", code:"ABCD1234", status:"active", hostType:"pi", instanceId:"pi1"};
  const data = {...active, messages:active.messages.map(m => m.role === "assistant" ? {...m,task} : m)};
  for (const scenario of ["success","changed","streaming","conflict","network"]) {
    const f = await fixture(data);
    const {ui,state,scope,$,input} = f;
    state.hostChoices.revision = 9;
    input.value = " 未发草稿\n第二行  ";
    ui.render();
    const chat = $("#chat-messages"), reply = chat.children[1], select = $("#workspace-host");
    assert.equal(reply.children[0].textContent,"NanoBot");
    assert.match(reply.textContent,/原任务宿主 Pi/);
    let posted = 0, reloads = 0;
    if (scenario === "changed") f.data = {...data, revision:8, activeId:"b"};
    if (scenario === "streaming") state.activeStreams.set("running",{});
    const saved = {default_instance_id:"nano1",revision:10};
    const bindings = {state, $:f.$, sessionScope:scope, conversations:ui, toast:t=>f.warnings.push(t),
      friendlyError:e=>e.code, renderComposerAttachments(){},
      scopedApi:() => async (path,options) => {
        posted++;
        assert.equal(path,"/api/hosts/default");
        assert.deepEqual(options.body,{instanceId:"nano1",expectedRevision:9});
        assert.equal($("#chat-form").inert,true);
        assert.equal(await ui.refresh(),false,"background polling waits for the host switch");
        if (scenario === "conflict") throw Object.assign(Error(), {code:"HOST_REVISION_CONFLICT"});
        if (scenario === "network") throw Object.assign(Error(), {code:"offline"});
        return saved;
      },
      enterWorkspace:async (account,keep) => {
        reloads++;
        assert.equal(account,state.account);
        assert.equal(keep,scenario === "success" ? saved : undefined);
        state.hostChoices = saved;
        if (!keep) input.value = "";
      },
      showHostChoices:choices=>{state.hostChoices=choices;select.value=choices.default_instance_id;ui.sync();},
    };
    const change = new Function(...Object.keys(bindings), code+"\nreturn changeDefaultHost;")(...Object.values(bindings));
    select.value = "nano1";
    await change();
    assert.equal(posted,scenario === "streaming" ? 0 : 1);
    assert.equal(reloads,["success","conflict"].includes(scenario) ? 1 : 0);
    assert.equal(input.value," 未发草稿\n第二行  ");
    assert.deepEqual(f.sends,[]);
    assert.equal(state.hostChanging, null);
    assert.equal(select.value, ["network","streaming"].includes(scenario) ? "pi1" : "nano1");
    if (scenario === "changed") {
      assert.equal(chat.children.length,0);
      assert.equal($("#chat-form").inert,true);
    } else {
      assert.equal(chat.children[1],reply);
      assert.equal(reply.children[0].textContent,"NanoBot");
      assert.equal(state.conversation.activeId,"a");
    }
    if (["success","streaming"].includes(scenario)) assert.deepEqual(f.warnings,[]);
  }
});

test("actual chat, history, SSE and refresh entry points show only the selected shared history", async () => {
  const f = await fixture();
  const timeline = createLegacyTimeline({
    state: f.state,
    conversations: f.ui,
    markWorkspaceTiming: () => {},
  });
  const observers = createObservers({
    state: f.state,
    conversations: f.ui,
  });
  const ui = {
    loadChat: timeline.loadChat,
    loadMoreHistory: timeline.loadMoreHistory,
    openTimelineStream: observers.openTimelineStream,
    reconcileTimeline: observers.reconcileTimeline,
    renderChatTimeline: timeline.renderChatTimeline,
  };
  const chat = f.$("#chat-messages");
  chat.append(Object.assign(f.document.createElement("article"), {textContent:"私有对话"}));
  f.state.historyMessages = new Map([["legacy", "旧历史"]]);
  f.state.taskCards = new Map([["task", "任务"]]);
  await ui.loadChat();
  assert.match(chat.textContent, /跨端提问 NanoBot · Telegram.*NanoBot跨端回答.*切回网页 Pi · 网页/);
  assert.equal(chat.children[1].children[0].title,"NanoBot · nano1");
  assert.doesNotMatch(chat.textContent, /私有对话|旧历史|任务/);
  const first = chat.children[0];
  assert.equal(await ui.loadMoreHistory(), false);
  ui.openTimelineStream();
  f.data = {...active, messages:[...active.messages, {...endpoints[0], seq:4, role:"assistant", text:"已同步"}]};
  await ui.reconcileTimeline();
  ui.renderChatTimeline();
  assert.equal(chat.children[0], first);
  assert.equal(chat.children.length, 4);
  assert.match(chat.textContent, /已同步/);
  f.data = {...active, activeId:"b", revision:8};
  await ui.loadChat();
  assert.equal(chat.children.length, 0);
  assert.equal(f.$("#chat-form").inert, true);
  assert.match(f.$("#conversation-notice").textContent, /刷新/);
});

test("a late fetch after logout, malformed directory, or stale mutation cannot merge another timeline", async () => {
  const f = await fixture();
  const refresh = f.ui.refresh();
  f.scope.dispose();
  f.ui.reset();
  await refresh;
  assert.equal(f.state.conversation, null);
  assert.equal(f.$("#chat-messages").textContent, "");
  const invalid = await fixture({});
  assert.equal(invalid.state.conversationBlocked, true);
  assert.equal(invalid.$("#chat-form").inert, true);
  const stale = await fixture();
  await stale.open();
  stale.postError = Object.assign(new Error(), {code:"CONVERSATION_CHANGED"});
  await stale.action("进入会话").events.click();
  assert.equal(stale.panel.open, false);
  assert.equal(stale.state.conversationBlocked, true);
  assert.equal(stale.reloads.length, 0);
});

test("shared composer keeps OA and daily questions in the conversation and keeps trials separate", async () => {
  const f = await fixture();
  const sent = [];
  const composer = createComposer({...f, getScope:() => f.scope, skillPicker:{},
    executeChatMessage:message => sent.push(message), queryOaPending:assert.fail, openToday:assert.fail,
    toast:message => f.warnings.push(message)});
  composer.renderComposerTrial();
  assert.equal(f.$("#composer-skill-picker").hidden, false);
  assert.equal(f.$("#attach-image").hidden, false);
  assert.equal(f.$("#image-input").disabled, false);
  assert.match(f.$("#image-input").accept, /application\/pdf/);
  await composer.addComposerFiles([{}]);
  f.input.value="未发送";
  composer.beginComposerTrial({});
  const send = () => composer.sendChat({preventDefault(){}, currentTarget:f.$("#chat-form")});
  f.input.value = "查看我的OA待办";
  await send();
  assert.equal(f.input.value, "");
  f.input.value = "今日清单";
  await send();
  assert.equal(f.input.value, "");
  f.input.value = "帮我总结今天的工作，看看还有哪些没写进日志。";
  await send();
  f.input.value = "普通问题";
  await send();
  assert.deepEqual(sent, ["查看我的OA待办", "今日清单", "帮我总结今天的工作，看看还有哪些没写进日志。", "普通问题"]);
  assert.equal(f.warnings.length, 2);
  const legacy = await fixture({revision:0, activeId:null, endpoints:[], conversations:[], messages:[]});
  assert.equal(legacy.$("#conversation-open").hidden, true);
  assert.equal(legacy.$("#chat-form").inert, false);
});

const skill = {id:"log-review", name:"日志总结", version:"1.2.3", status:"enabled", assigned:true,
  profiles:{review:{needs_source:true, sources:["mine", "team"]}}};
const catalog = {source_names:{mine:"个人日志", team:"团队日志"}, items:[
  skill,
  {...skill, id:"draft", status:"draft"},
  {...skill, id:"disabled", status:"disabled"},
  {...skill, id:"unassigned", assigned:false},
  {...skill, id:"blocked", profiles:{review:{needs_source:true, missing:["查询权限"]}}},
]};
const choice = {skill_id:skill.id, version:skill.version, profile:"review", source_id:"mine"};

test("only a server-linked assistant task can open details or resume by code, without the draft's skill", async () => {
  const task = {taskId:"original", code:"ABC12345", title:"工作日志填报", kind:"fill", status:"waiting_user"};
  const withStatus = status => ({...active, messages:[
    {...active.messages[0], task, text:"继续原任务 12345678"},
    {...active.messages[1], task:{...task, status, url:"https://private.example.test/"}},
    {...active.messages[1], seq:3, task:{...task, taskId:"other", code:"wrong"}, text:"继续原任务 ABC12345"},
  ]});
  const f = await fixture(withStatus("waiting_user"));
  f.input.value = "保留草稿";
  f.state.composerSkillChoice = choice;
  f.ui.render();
  const chat = f.$("#chat-messages");
  const actions = () => descendants(chat).filter(n => n.tag === "button");
  assert.deepEqual(actions().map(button => button.textContent), ["打开原任务", "继续原任务"]);
  assert.match(chat.textContent, /工作日志填报 · 等待确认/);
  assert.doesNotMatch(chat.textContent, /private\.example/);
  assert.equal(descendants(chat).filter(n => n.tag === "a").length, 0);
  const [open, resume] = actions();
  await open.events.click();
  await resume.events.click();
  assert.deepEqual(f.views, ["tasks", "chat"]);
  assert.deepEqual(f.details, ["original"]);
  assert.deepEqual(f.sends, [["继续原任务 ABC12345"]]);
  assert.equal(f.input.value, "保留草稿");
  assert.equal(f.state.composerSkillChoice, choice);
  await f.ui.continueTask("unlinked", {});
  for (const status of ["succeeded", "outcome_unknown", "canceled", "expired", "failed"]) {
    f.data = withStatus(status);
    await f.ui.refresh();
    assert.deepEqual(actions().map(button => button.textContent), ["打开原任务"]);
    await resume.events.click();
  }
  assert.equal(f.sends.length, 1);
});

test("conversation changes during navigation cannot send a continuation in the destination", async () => {
  const task = {taskId:"original", code:"1234ABCD", status:"active"};
  const f = await fixture({...active, messages:[{...active.messages[1], task}]});
  const continuing = f.ui.continueTask("original", {});
  f.state.conversation = {...active, activeId:"b", revision:8};
  await continuing;
  assert.equal(f.sends.length, 0);
});
const withSetting = (skillChoice, revision) => ({...active, revision, conversations:[
  {...active.conversations[0], skillChoice, skillName:"日志总结", sourceName:"个人日志"}, active.conversations[1],
]});

function skillControls(f) {
  const bodies = [], paths = [];
  const {document, $, state, scope, input} = f;
  const shared = {document, $, state, getScope:() => scope, toast:message => f.warnings.push(message)};
  const picker = createSkillPicker({...shared, savePreference:f.ui.savePreference,
    api:async path => { paths.push(path); return catalog; }});
  picker.bind();
  const {fetchChatStreamResponse} = createWorkspaceRequests({document:{cookie:""},
    fetch:async (path, request) => {
      assert.equal(path, "/api/chat/send-stream");
      bodies.push(JSON.parse(request.body));
    }});
  const composer = createComposer({...shared, skillPicker:picker, openToday:assert.fail, queryOaPending:assert.fail,
    executeChatMessage:(message, _, attachments, skillTrial, accepted, canceled, continuation, skillChoice) =>
      fetchChatStreamResponse({message, attachments, skillTrial, skillChoice, idempotencyKey:"stream",
        hostSelection:conversationSelection(state.conversation), activeStream:{controller:new AbortController()}})});
  const send = message => {
    input.value = message;
    return composer.sendChat({preventDefault(){}, currentTarget:$("#chat-form")});
  };
  const change = (id, value) => {
    const element = $("#composer-skill" + id);
    element.value = value;
    element.events.change();
  };
  return {send, picker, change, bodies, paths, save:$("#composer-skill-default").events.click};
}

test("shared picker sends the approved choice separately, supports opt-out and rejects stale versions or sources", async () => {
  const f = await fixture(), {picker, change, send, paths, bodies} = skillControls(f);
  await picker.expand();
  assert.deepEqual(paths, ["/api/skills?shared=1"]);
  assert.deepEqual(f.$("#composer-skill").children.map(option => option.value), ["", "-", "log-review"]);
  change("", "log-review");
  assert.match(f.$("#composer-skill-notice").textContent, /自然周.*本轮选定来源/);
  change("-source", "mine");
  const prompt = "总结今天的工作日志";
  await send(prompt);
  assert.deepEqual(bodies[0], {message:prompt, skillChoice:choice, conversation:{id:"a", revision:7},
    attachments:[], idempotencyKey:"stream"});
  assert.equal(f.state.composerSkillChoice, null);
  await picker.expand();
  change("", "-");
  await send("今日清单");
  assert.deepEqual(bodies[1].skillChoice, {disabled:true});
  await send("简化上面的回复");
  assert.ok(!("skillChoice" in bodies[2]));
  for (const stale of [{...choice, version:"1.0.0"}, {...choice, source_id:"old"}]) {
    await picker.expand(stale);
    await send(prompt);
    assert.equal(f.input.value, prompt);
    assert.match(f.$("#composer-skill-notice").textContent, /重新选择/);
    assert.equal(f.$("#composer-skill-default").hidden, true);
  }
  assert.equal(bodies.length, 3);
});

test("a revoked default exposes no previous identifier and can be reset without sending", async () => {
  const f = await fixture(withSetting({unavailable:true}, 7));
  const {picker, save, bodies} = skillControls(f);
  await picker.expand();
  assert.match(f.$("#composer-skill-notice").textContent, /默认助手不可用/);
  assert.equal(f.$("#composer-skill-default").hidden, false);
  await save();
  assert.equal(f.posts.at(-1).skillChoice, null);
  assert.equal(bodies.length, 0);
});

test("OA and work-log choices cannot be made a shared conversation default", async () => {
  for (const [id, profile] of [["oa-pending", "single"], ["oa-work-log", "fill"]]) {
    const f = await fixture();
    const {picker, save, bodies, send} = skillControls(f);
    const item = {...skill, id, profiles:{[profile]:{available:true}}};
    picker.choose(item, {items:[item]});
    assert.equal(f.$("#composer-skill-default").hidden, true);
    assert.match(f.$("#composer-skill-notice").textContent, /仅本轮.*可信卡/);
    await save();
    assert.equal(f.posts.length, 0);
    await send("本轮选择");
    assert.deepEqual(bodies[0].skillChoice, {skill_id:id, version:item.version, profile});
    assert.equal(f.state.composerSkillChoice, null);
  }
});

test("shared default applies only to this conversation, survives per-turn opt-out and resets without sending the draft", async () => {
  const f = await fixture(), {picker, change, send, save, bodies} = skillControls(f);
  const setting = f.$("#composer-skill-default");
  f.input.value = "未发送的问题";
  await picker.expand();
  assert.equal(setting.hidden, true);
  change("", "log-review");
  change("-source", "mine");
  assert.equal(setting.hidden, false);
  f.data = withSetting(choice, 8);
  const inflight = save();
  assert.equal(f.$("#chat-form").inert, true);
  await inflight;
  assert.equal(f.$("#chat-form").inert, false);
  assert.deepEqual(f.posts, [{action:"preference", conversationId:"a", expectedRevision:7, skillChoice:choice}]);
  assert.match(f.$("#conversation-notice").textContent, /日志总结.*1.2.3.*总结与复核.*个人日志/);
  assert.equal(f.input.value, "未发送的问题");
  assert.equal(f.state.composerSkillChoice, null);
  assert.equal(bodies.length, 0);
  await picker.expand();
  assert.match(f.$("#composer-skill-notice").textContent, /日志总结/);
  change("", "-");
  await send("简单打招呼");
  assert.deepEqual(bodies[0].skillChoice, {disabled:true});
  assert.deepEqual(bodies[0].conversation, {id:"a", revision:8});
  assert.equal(f.posts.length, 1);
  await picker.expand();
  change("", "-");
  f.data = withSetting({disabled:true}, 9);
  await save();
  assert.match(f.$("#conversation-notice").textContent, /已关闭自动匹配/);
  await picker.expand();
  assert.match(setting.textContent, /恢复/);
  f.data = withSetting(null, 10);
  await save();
  assert.deepEqual(f.posts.slice(1), [
    {action:"preference", conversationId:"a", expectedRevision:8, skillChoice:{disabled:true}},
    {action:"preference", conversationId:"a", expectedRevision:9, skillChoice:null},
  ]);
  assert.equal(bodies.length, 1);
  assert.doesNotMatch(f.$("#conversation-notice").textContent, /已关闭/);
});

test("a rejected preference retains the selection and a stale revision blocks further sending", async () => {
  const f = await fixture(), {picker, save, send, bodies} = skillControls(f);
  f.input.value = "草稿";
  await picker.expand(choice);
  f.postError = Object.assign(new Error(), {code:"INVALID_REQUEST"});
  await save();
  assert.deepEqual(f.state.composerSkillChoice, choice);
  assert.equal(f.input.value, "草稿");
  assert.match(f.warnings.at(-1), /未保存/);
  f.postError = Object.assign(new Error(), {code:"CONVERSATION_CHANGED"});
  await save();
  assert.equal(f.state.conversationBlocked, true);
  await send("草稿");
  assert.equal(bodies.length, 0);
  assert.equal(f.input.value, "草稿");
});

test("shared catalog keeps private methods separate and reads actual load events independently", async () => {
  let privateLoads = 0;
  const f = await fixture(), chosen = [], paths = [];
  const {$, document, state} = f;
  state.recentSkillEvents = [];
  const use = Object.assign(document.createElement("button"), {dataset:{section:"use"},classList:{toggle(){}}});
  $("#skill-sections").querySelectorAll = () => [use];
  const library = createSkillLibrary({$, document, state, getScope:() => f.scope,
    api:async path => {
      paths.push(path);
      return {...catalog, recent_usage:[
        {skill_id:"log-review",status:"succeeded",completed_reads:1}, {skill_id:"log-review",status:"succeeded",empty_reads:1},
        {skill_id:"unassigned",status:"succeeded"}, {skill_id:"log-review",status:"failed"},
      ]};
    }, addSkillFeedback(){}, loadSkillDrafts:assert.fail,
    personalMethods:{reset(){}, render(){}, load(){privateLoads++;}}, selectSkill:item => chosen.push(item.id)});
  library.bind();
  library.reset();
  await library.load();
  use.events.click();
  assert.deepEqual(paths, ["/api/skills?shared=1&usage=1"]);
  assert.ok(privateLoads);
  $("#skill-order").value = "frequent";
  $("#skill-order").events.change();
  assert.match($("#skill-list").textContent, /近期加载 2 次.*完整读取 1 次.*查完无记录 1 次/);
  assert.equal($("#skill-list").children.length,1);
  assert.match($("#skill-list").textContent, /人员编号____今天/);
  assert.match($("#skill-list").textContent, /来源____中人员编号____上周的工作日志生成周报草稿/);
  assert.match($("#skill-list").textContent, /补查本周日志核对后续/);
  descendants($("#skill-list")).find(node => node.textContent === "使用此助手").events.click();
  assert.deepEqual(chosen,["log-review"]);
});

test("shared answers identify the skill actually used by the responding host without displaying internal proof", async () => {
  const used = {id:skill.id, name:skill.name, version:"1.2.3", profile:"review", source_id:"mine", content_hash:"private-hash",
    via:"default", read:{start_date:"2026-08-30", end_date_exclusive:"2026-08-31", matching:4}};
  const f = await fixture({...active, messages:active.messages.map(row => ({...row, skill:used}))});
  f.ui.render();
  const chat = f.$("#chat-messages");
  assert.doesNotMatch(chat.children[0].textContent, /日志总结/);
  assert.match(chat.children[1].textContent, /NanoBot.*Telegram.*日志总结.*1.2.3.*总结与复核.*mine/);
  assert.match(chat.children[1].textContent, /会话默认.*中央已读取 4 条日志.*2026-08-30 至 2026-08-31（不含）/);
  assert.doesNotMatch(chat.textContent, /未自动扩大范围/);
  f.data = {...active, messages:[{...active.messages[1], seq:4, skill:{...used, read:{...used.read,matching:0}}}]};
  await f.ui.refresh();
  assert.match(chat.textContent, /读取 0 条日志.*请核对来源、人员编号和日期.*未自动扩大范围/);
  assert.doesNotMatch(chat.textContent, /private-hash/);
  f.data = {...active, messages:[]};
  await f.ui.refresh();
  assert.doesNotMatch(chat.textContent, /日志总结|跨端提问|跨端回答/);
});

test("rechecking a composer choice waits for the destination host and never moves it to a different conversation", async () => {
  const source = readFileSync(new URL("../agentbridge/workspace/static/workspace.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function reloadHostWorkspace("), source.indexOf("async function enterWorkspace("));
  for (const activeId of ["a", "b", null]) {
    const f = await fixture();
    const {state, scope, $} = f;
    state.composerSkillChoice = choice;
    f.input.value = "没发出的草稿";
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const restored = [];
    const bindings = {state, sessionScope:scope, $, renderComposerAttachments(){},
      skillPicker:{expand:selection => restored.push(selection)},
      enterWorkspace:async () => {
        state.composerSkillChoice = null;
        state.conversation = null;
        f.input.value = "";
        await pending;
        state.conversation = {...active, activeId};
      }};
    const reload = new Function(...Object.keys(bindings), code + "\nreturn reloadHostWorkspace;")(...Object.values(bindings));
    const loading = reload();
    assert.equal(restored.length,0);
    finish();
    assert.equal(await loading,true);
    assert.deepEqual(restored, activeId === "a" ? [choice] : []);
    assert.equal(f.input.value, "没发出的草稿");
  }
});

test("stream request carries the shared selection including explicit private mode after leaving", async () => {
  const bodies = [];
  const {fetchChatStreamResponse} = createWorkspaceRequests({document:{cookie:""},
    fetch:async (_, request) => bodies.push(JSON.parse(request.body))});
  for (const selection of [active, {revision:8,activeId:null}, {revision:0,activeId:null}]) {
    await fetchChatStreamResponse({message:"内容", attachments:[], idempotencyKey:"key",
      hostSelection:{instanceId:"pi1", expectedRevision:5, ...conversationSelection(selection)},
      activeStream:{controller:new AbortController()}});
  }
  assert.deepEqual(bodies.map(body => body.conversation), [{id:"a", revision:7}, {id:null, revision:8}, undefined]);
  assert.ok(bodies.every(body => body.instanceId === "pi1" && body.expectedRevision === 5));
});

async function sharedSend(events) {
  const f = await fixture();
  const {state, document, $, scope} = f;
  const newNode = document.createElement;
  document.createElement = tag => {
    const node = newNode(tag);
    node.prepend = item => node.insertBefore(item, node.children[0]);
    node.classList.remove = value => { node.className = node.className.replace(value, ""); };
    Object.defineProperties(node, {
      isConnected:{get:() => Boolean(node.parentNode)},
      lastElementChild:{get:() => node.children.at(-1)},
    });
    return node;
  };
  const scrollChat = () => {}, attachDispatchCancel = () => {};
  const progress = createChatProgress({state, document, $, scrollChat, attachDispatchCancel,
    scheduleChatRefresh() {}, renderMarkdown:(node,text) => { node.textContent = text; }});
  const stream = createChatStream({...progress, state, getScope:() => scope, attachDispatchCancel,
    agentFailureMessage:text => text,
    fetchChatStreamResponse:async () => new Response(events.map(([kind, data]) =>
      "event: " + kind + "\ndata: " + JSON.stringify(data) + "\n\n").join("")),
  });
  const bindings = {...progress, ...stream, document, state, $, sessionScope:scope, scrollChat,
    setTimelineNode() {}, setBusy() {}, renderComposerTrial() {}, renderSkillTrialStatus() {},
    scopedApi() {}, markWorkspaceTiming() {}, dismissTerminalLiveMessages() {},
    crypto:{randomUUID:() => "browser-key"}, isCancellation:() => false, friendlyError:error => error.message,
    lifecycle:{clearTimer() {}}, conversationSelection, publicCommand, conversations:f.ui, renderChatTimeline:f.ui.render,
    messageElement:message => Object.assign(newNode("article"), {textContent:message.text})};
  const source = readFileSync(new URL("../agentbridge/workspace/static/workspace.js", import.meta.url), "utf8");
  const code = source.slice(source.indexOf("async function executeChatMessage("), source.indexOf("function scheduleChatRefresh("));
  const send = new Function(...Object.keys(bindings), code + "\nreturn executeChatMessage;")(...Object.values(bindings));
  const persisted = events.at(-1)[1].state === "final";
  if (persisted) f.data = {...active, messages:[...active.messages,
    {...endpoints[0], seq:4, role:"user", text:"网页新问题"}, {...endpoints[0], seq:5, role:"assistant", text:"网页新回答"}]};
  await send("网页新问题");
  await f.ui.refresh();
  assert.equal(state.activeStreams.size, 0);
  assert.equal(state.liveMessages.size, 0);
  assert.equal(state.localMessages.size, 0);
  assert.doesNotMatch($("#chat-messages").textContent, /正在交给智能体处理|正在连接智能体/);
  return f;
}

const queued = ["progress", {phase:"queued", runId:"shared:server-key", label:"请求已保存，正在连接智能体"}];
const dispatching = ["progress", {phase:"dispatching", runId:"shared:server-key", label:"正在交给智能体处理"}];
const accepted = ["accepted", {runId:"host-id"}];

test("shared server dispatch key, local UUID and host run produce just one completed pair", async () => {
  const f = await sharedSend([queued, dispatching, accepted, ["chat", {runId:"host-id", state:"final", text:"网页新回答"}]]);
  assert.equal(f.$("#chat-messages").children.length, 5);
  assert.match(f.$("#chat-messages").textContent, /网页新问题.*网页新回答/);
  assert.equal(f.$("#conversation-error").hidden, true);
});

test("shared failures before or after acceptance and stream interruptions leave a draft and alert outside history", async () => {
  for (const events of [
    [queued, ["chat", {runId:"shared:server-key", state:"aborted", text:"已取消等待"}]],
    [queued, dispatching, accepted, ["chat", {runId:"host-id", state:"error", text:"回复失败"}]],
    [queued, dispatching, accepted],
  ]) {
    const f = await sharedSend(events);
    assert.equal(f.input.value, "网页新问题");
    assert.equal(f.$("#conversation-error").hidden, false);
    assert.match(f.$("#conversation-error").textContent, /已取消等待|回复失败|未能确认发送结果/);
    assert.doesNotMatch(f.$("#chat-messages").textContent, /网页新问题|回复失败|已取消等待/);
    f.ui.reset();
    assert.equal(f.$("#conversation-error").textContent, "");
  }
});

test("OpenClaw messages preserve the native host and distinguish Web from Telegram", async () => {
  const f = await fixture({...active, messages:["web","telegram"].map((channel,i) => ({
    hostType:"openclaw", instanceId:"openclaw-default", channel, seq:i+1,
    role:i ? "assistant" : "user", text:i ? "回答" : "提问",
  }))});
  f.ui.render();
  const chat = f.$("#chat-messages").textContent;
  assert.match(chat,/提问 OpenClaw · 网页.*OpenClaw回答 Telegram/);
  assert.equal(f.$("#chat-messages").children[1].children[0].title,"OpenClaw · openclaw-default");
  assert.doesNotMatch(chat,/NanoBot/);
});

test("cancel asks Central for a challenge only on the current card, restore is scoped to expired tasks", async () => {
  const card = {taskId:"original",code:"CAFE1234",kind:"fill",status:"waiting_user",canCancel:true};
  const data = patch => ({...active,messages:[{...active.messages[1],task:{...card,...patch}}]});
  const f = await fixture(data({cardRevision:"initial"}));
  f.ui.render();
  const buttons = () => descendants(f.$("#chat-messages")).filter(n => n.tag === "button");
  assert.deepEqual(buttons().map(n => n.textContent), ["打开原任务","继续原任务","取消原任务"]);
  const cancel = buttons()[2];
  f.data = data({cardRevision:"new"});
  await f.ui.refresh();
  await cancel.events.click();
  assert.deepEqual(f.sends,[]);
  await buttons()[2].events.click();
  assert.deepEqual(f.sends,[["取消原任务 CAFE1234"]]);
  f.data = data({status:"expired",canRestore:true,canCancel:false,cardRevision:"new"});
  await f.ui.refresh();
  assert.deepEqual(buttons().map(n => n.textContent), ["打开原任务","恢复原任务"]);
  f.approvals.push(false,true);
  await buttons()[1].events.click();
  assert.equal(f.sends.length,1);
  await buttons()[1].events.click();
  assert.deepEqual(f.sends.at(-1),["恢复原任务 CAFE1234"]);
  f.data = data({status:"canceled",canRestore:false,canCancel:false});
  await f.ui.refresh();
  assert.deepEqual(buttons().map(n => n.textContent), ["打开原任务"]);
});
test("ordinary conversation never shows the task bar, including after completion", async () => {
  for (const status of ["succeeded","failed","expired","canceled","waiting_user"]) {
    const data=signedTasks();
    data.messages.at(-1).task.status=status;
    const f=await fixture(data);
    f.ui.render();
    assert.equal(f.$("#composer-context").hidden,true);
    if (status!=="waiting_user") {
      typeDraft(f,"请看新清单");
      taskButton(f,"引用这条",0).events.click();
      assert.equal(f.warnings.length,0);
      assert.equal(f.ui.turn.selection().reply,1);
    }
  }
});

test("a tab freezes its signed view on input, keeps drafts separate per task and acknowledges rendering", async () => {
  const make = (seq,code) => ({...active.messages[1], seq,
    task:{taskId:code, title:"事项 "+code, status:"waiting_user", kind:"single", code}});
  const a = make(2,"A1234567"), b = make(4,"B1234567");
  const initial = {...active, messages:[a], context:{seen:[[1,"old"]],viewId:"old"}};
  const f = await fixture(initial);
  f.ui.render();
  assert.equal(f.posts[0].action, "present");
  assert.deepEqual(f.posts[0].context, initial.context);
  f.input.value = "稍后再说";
  f.input.events.input();
  f.data = {...initial, messages:[a,b], context:{seen:[[1,"old"],[2,"new"]],viewId:"new"}};
  await f.ui.refresh();
  assert.equal(f.ui.turn.selection().viewId,"old");
  assert.match(f.$("#composer-context").textContent,/A1234567/);
  const switchTo = i => descendants(f.$("#chat-messages")).filter(el => el.tag === "button" && el.textContent === "切回此事项")[i].events.click();
  switchTo(0);
  assert.equal(f.input.value, "稍后再说");
  assert.equal(f.ui.turn.selection().focus, 1);
  f.input.value = "任务 A 的草稿";
  f.input.events.input();
  switchTo(1);
  assert.equal(f.input.value, "");
  assert.equal(f.ui.turn.selection().focus, 2);
  switchTo(0);
  assert.equal(f.input.value, "任务 A 的草稿");
  assert.equal(f.ui.turn.selection().focus, 1);
  assert.equal(f.sends.length, 0);
  f.ui.reset();
  assert.equal(f.ui.turn.selection(), undefined);
});
test("current document quotes the correct version and sends only the signed reference", async () => {
  const item = {...active.messages[1], document:{id:"BBBBAAAA",version:2,state:"current"}};
  const f = await fixture({...active, messages:[item], context:{seen:[[1,"signed"]],viewId:"view"}});
  f.ui.render();
  const all = () => descendants(f.$("#chat-messages"));
  const menu = all().find(e => e.tag === "details");
  menu.open = true;
  menu.events.toggle();
  all().find(e => e.tag === "button" && e.textContent === "引用此版").events.click();
  assert.deepEqual(f.ui.turn.selection(), {seen:[[1,"signed"]],viewId:"view",reply:1});
  assert.equal(f.sends.length,0);
  f.ui.turn.sent();
  assert.equal(f.ui.turn.selection().reply, undefined);
});
test("skip memory applies to the pending text once and never mutates the signed view", async () => {
  const context={seen:[[1,"old"]],viewId:"signed"};
  const data={...active,memoryReading:true,context,messages:[{...active.messages[1],
    contextUsage:{memoryFields:["项目统计周期"], summarySources:[2]}}]};
  const f=await fixture(data);
  f.ui.render();
  assert.equal(f.$("#memory-skip").hidden,false);
  assert.match(f.$("#chat-messages").textContent,/已使用 · 项目统计周期/);
  assert.match(f.$("#chat-messages").textContent,/序号 1–2/);
  f.input.value="今天的问题";
  f.input.events.input();
  f.$("#skip-memory").checked=true;
  const limits = {noFetch:true, previewOnly:true};
  f.$("#turn-limits").open = true;
  for (const key of Object.keys(limits)) f.$("#"+key).checked=true;
  f.$("#turn-limits").events.change();
  assert.equal(f.$("#turn-limits-open").textContent, "本轮限制 · 2");
  await f.ui.refresh({switchingHost:true});
  assert.deepEqual(f.ui.turn.limits(),limits);
  assert.deepEqual(f.ui.turn.selection(),{...context,skipMemory:true});
  assert.equal(context.skipMemory,undefined);
  f.ui.turn.sent();
  assert.deepEqual(f.ui.turn.limits(),{});
  assert.equal(f.$("#turn-limits").open, false);
  assert.equal(f.$("#turn-limits-open").textContent, "本轮限制");
  assert.equal(f.ui.turn.selection().skipMemory,undefined);
  f.ui.reset();
  assert.equal(f.$("#memory-skip").hidden,true);
  const html = readFileSync(new URL("../agentbridge/workspace/static/index.html", import.meta.url), "utf8");
  assert.match(html, /<details id="turn-limits"[^>]*>/);
  assert.match(html, /id="noFetch"/);
  assert.match(html, /id="previewOnly"/);
  assert.doesNotMatch(html, /id="noHistory"|id="noSend"/);
});

test("local number checks select one page and never request model consent", async () => {
  const file = {number:3,id:"third",pages:4,bytes:986,name:"notes.pdf",expires:Date.now()/1000+60};
  const context = {seen:[[1,1]],viewId:"visible"};
  const f = await fixture({...active,context,messages:[{...active.messages[0],sharedFiles:[file]}]});
  f.ui.render();
  const chat=f.$("#chat-messages");
  const page=descendants(chat).find(n=>n.tag==="select");
  page.value="4";
  page.events.change();
  assert.match(chat.textContent,/提取第 3 个文件第 4 页的字段「金额」/);
  const button=descendants(chat).find(n=>n.tag==="button" && n.textContent==="核对数字");
  await button.events.click();
  assert.equal(f.sends[0][0],"核对第 3 个文件第 4 页的数字");
  assert.deepEqual(f.sends[0].at(-1),{...context,reply:1,skipMemory:true});
  assert.ok(f.posts.every(p=>p.action==="present"));
});

test("file answers recheck their original page with no upload card in view", async () => {
  for (const detail of [{method:"ocr",coverage:"ocr-regions"},{format:"image",model:"test/fixture",coverage:"rendered-page"}]) {
    const media={id:"original",number:4,page:2,expires:Date.now()/1000+120,...detail};
    const context={seen:[[9,9]],viewId:"visible"};
    const message={...active.messages[1],seq:18,contextUsage:{media}};
    const f=await fixture({...active,context,messages:[message]});
    f.input.value="保留的业务草稿";
    f.ui.render();
    const chat=f.$("#chat-messages");
    const find=fn=>descendants(chat).find(fn);
    const press=text=>find(n=>n.tag==="button" && n.textContent===text).events.click();
    assert.equal(find(n=>n.tag==="select"),undefined);
    assert.equal(find(n=>n.textContent==="移除"),undefined);
    assert.match(chat.textContent,/第 4 个文件 · 第 2 页/);
    assert.match(chat.textContent, detail.model ? /整页静态渲染图/ : /仅本地识别区域/);
    f.data={page:2,mime:"image/jpeg",content:"JPEG"};
    await press("回查原页");
    assert.deepEqual(f.posts.at(-1),{action:"mediaPreview",id:"original",conversationId:"a",expectedRevision:7,page:2});
    assert.equal(find(n=>n.tag==="img").src,"data:image/jpeg;base64,JPEG");
    await press("收起预览");
    assert.equal(f.sends.length,0);
    if (detail.model) {
      assert.match(chat.textContent,/模型概括可能省略数字/);
      await press("核对数字");
      await press("核对原文");
      assert.deepEqual(f.sends.map(args=>args[0]),["核对第 4 个文件第 2 页的数字","核对第 4 个文件第 2 页的原文"]);
      for (const args of f.sends) assert.deepEqual(args.at(-1),{...context,reply:9,skipMemory:true});
    }
    assert.equal(f.input.value,"保留的业务草稿");
    const stale=press("回查原页");
    f.state.conversation={...f.state.conversation,messages:[]};
    await stale;
    assert.equal(find(n=>n.tag==="img"),undefined);
    await press("回查原页");
    assert.match(f.warnings.at(-1),/原文件或会话已变化/);
  }
});

test("shared files authorize one numbered page, preserve drafts and discard stale previews", async () => {
  const file = {number:2,id:"second",pages:3,bytes:1234,name:"notes.pdf",expires:Math.floor(Date.now()/1000)+120,
    album:"abcde",order:13,part:1,receivedPosition:2,albumReceived:2};
  const message = {...active.messages[0],sharedFiles:[file]};
  const context = {seen:[[1,1]],viewId:"visible"};
  const f = await fixture({...active, context, messages:[message,active.messages[1]]});
  f.input.value = "保留的业务草稿";
  f.ui.render();
  const chat = f.$("#chat-messages");
  const find = (tag,text) => descendants(chat).find(node => node.tag===tag && (!text || node.textContent===text));
  const click = text => find("button",text).events.click();
  const page = find("select");
  assert.equal(page.attributes["aria-label"],"第 2 个文件的页码");
  assert.match(chat.textContent,/原消息 13 的第 1 件 · 按已收原序第 2 件（已收 2 件，总数未知）/);
  assert.equal(page.children.length,3);
  page.value="3";
  const before=f.posts.length;
  f.state.hostChanging = "p";
  await click("概括页图");
  assert.match(f.warnings.at(-1),/切换宿主/);
  assert.equal(f.sends.length,0);
  f.state.hostChanging=null;
  f.state.activeStreams.set("request",{});
  await click("预览");
  assert.match(f.warnings.at(-1),/等待当前回复/);
  f.state.activeStreams.clear();
  f.approvals.push(false);
  await click("移除");
  assert.equal(f.posts.length,before);
  const original=f.data;
  f.data={page:3,mime:"image/jpeg",content:"JPEG"};
  await click("预览");
  assert.equal(find("img").src,"data:image/jpeg;base64,JPEG");
  assert.deepEqual(f.posts.at(-1), {action:"mediaPreview",id:"second",conversationId:"a",expectedRevision:7,page:3});
  const pending=click("预览");
  page.value="1";
  page.events.change();
  await pending;
  assert.equal(find("img"),undefined);
  f.data=original;
  await click("提取文字");
  await click("概括文字");
  await click("概括页图");
  assert.deepEqual(f.sends.map(args=>args[0]),[
    "提取第 2 个文件第 1 页","把第 2 个文件第 1 页的文字发给模型","把第 2 个文件第 1 页发给模型"
  ]);
  for (const args of f.sends) {
    assert.deepEqual(args.at(-1),{...context,reply:1,skipMemory:true});
    assert.deepEqual(args[2],[]);
  }
  assert.equal(f.input.value,"保留的业务草稿");
  f.state.conversation={...original,revision:8};
  await click("提取文字");
  assert.match(f.warnings.at(-1),/原文件或会话已变化/);
  assert.equal(f.sends.length,3);
});

function signedTasks(revision=7, version="a1", epoch=1) {
  const task = (seq,code) => ({...active.messages[1],seq,
    task:{taskId:code,code,title:"同名审批",kind:"single",status:"waiting_user"}});
  return {...active, revision, memoryReading:true,
    conversations:active.conversations.map(c=>({...c,epoch})),
    messages:[task(2,"ABC12345"),task(4,"DEF12345")],
    context:{seen:[[1,version],[2,"b1"]], viewId:"signed-"+revision+version}};
}
const taskButton = (f, label, i=0) => descendants(f.$("#chat-messages")).filter(el=>
  el.tag==="button" && el.textContent===label)[i];
function typeDraft(f,text) {
  f.input.value=text;
  f.input.events.input();
}

test("only server-issued cancellation can be confirmed, declined or abandoned", async () => {
  for (const accept of [true,false]) {
    const data=signedTasks();
    data.messages[0].task.canCancel=true;
    data.messages[0].cancelConfirmation={proof:"opaque",version:"v-test",expires:Date.now()/1000+60};
    const f=await fixture(data);
    f.ui.render();
    typeDraft(f,"留在 B 的文字");
    const button=taskButton(f,accept?"确认取消原任务":"保留原任务");
    const submitted=()=>f.posts.filter(p=>p.action==="taskCancel");
    if (accept) {
      f.approvals.push(false,true);
      await button.events.click();
      assert.deepEqual(submitted(),[]);
    }
    await button.events.click();
    await button.events.click();
    assert.deepEqual(submitted(),[{action:"taskCancel",conversationId:"a",expectedRevision:7,
      ticket:1,proof:"opaque",confirm:accept}]);
    assert.equal(f.input.value,"留在 B 的文字");
    assert.deepEqual(f.sends,[]);
  }
});

test("typing on B parks the draft on B and cannot quote A or clear a stale version", async () => {
  for (const explicit of [false,true]) for (const stale of [false,true]) {
    const f=await fixture(signedTasks());
    f.ui.render();
    if (explicit) taskButton(f,"切回此事项",1).events.click();
    typeDraft(f,"请修改 B");
    f.$("#skip-memory").checked=true;
    if (stale) {
      f.data=signedTasks(8);
      f.data.context.seen[1][1]="b2";
      await f.ui.savePreference(null);
    }
    const previous=f.ui.turn.selection();
    taskButton(f,"引用这条",0).events.click();
    assert.match(f.warnings.at(-1),/当前事项不同/);
    assert.deepEqual(f.ui.turn.selection(),previous);
    assert.equal(f.$("#chat-form .send-button").disabled,stale);
    assert.equal(f.input.value,"请修改 B");
    taskButton(f,"切回此事项",0).events.click();
    assert.equal(f.input.value,"");
    assert.equal(f.$("#skip-memory").checked,false);
    typeDraft(f,"A 自己的文字");
    taskButton(f,"切回此事项",1).events.click();
    assert.equal(f.input.value,"请修改 B");
    if(stale) {
      assert.equal(f.ui.turn.selection(),null);
      taskButton(f,"切回此事项",1).events.click();
    }
    assert.deepEqual(f.ui.turn.selection(),{...f.data.context,focus:2,skipMemory:true});
    await new Promise(resolve=>setImmediate(resolve));
    const intents=f.posts.filter(p=>p.action==="taskFocus");
    assert.equal(new Set(intents.map(i=>i.page)).size,1);
    assert.ok(intents.length>=2);
    assert.ok(!JSON.stringify(intents).includes("请修改 B"));
    assert.deepEqual(f.sends,[]);
  }
});

test("setting changes keep the selected approval, parked drafts, explicit quote and skip bound to the new signed view", async () => {
  const f=await fixture(signedTasks());
  f.ui.render();
  taskButton(f,"切回此事项",1).events.click();
  typeDraft(f,"B 稍后");
  taskButton(f,"引用这条",1).events.click();
  taskButton(f,"切回此事项").events.click();
  typeDraft(f,"帮我拟一个审批意见");
  f.$("#skip-memory").checked=true;
  f.data=signedTasks(8);
  assert.equal(await f.ui.savePreference(null),true);
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context, focus:1, skipMemory:true});
  assert.match(f.$("#composer-context").textContent,/同名审批/);
  assert.doesNotMatch(f.$("#composer-context").textContent,/ABC12345/);
  assert.equal(f.input.value,"帮我拟一个审批意见");
  taskButton(f,"切回此事项",1).events.click();
  assert.equal(f.input.value,"B 稍后");
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context, reply:2});
  taskButton(f,"切回此事项").events.click();
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context, focus:1, skipMemory:true});
  assert.deepEqual(f.sends,[]);
});

test("refresh after a cursor conflict can restore the same conversation without dropping selection", async () => {
  const f=await fixture(signedTasks());
  f.ui.render();
  taskButton(f,"切回此事项").events.click();
  typeDraft(f,"改短一点");
  f.$("#skip-memory").checked=true;
  f.data = signedTasks(8);
  assert.equal(await f.ui.refresh(),false);
  assert.equal(f.$("#chat-form").inert,true);
  assert.equal(await f.ui.refresh(),true);
  assert.equal(f.$("#chat-form").inert,false);
  assert.match(f.$("#chat-messages").textContent,/同名审批/);
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context,focus:1,skipMemory:true});
  assert.equal(f.input.value,"改短一点");
});

test("changed card blocks button and keyboard until the same task is selected again", async () => {
  const f=await fixture(signedTasks());
  f.ui.render();
  taskButton(f,"切回此事项").events.click();
  typeDraft(f,"帮我拟一个审批意见");
  f.$("#skip-memory").checked=true;
  f.data=signedTasks(8,"a2");
  await f.ui.savePreference(null);
  assert.match(f.$("#composer-context").textContent,/重新选择/);
  assert.equal(f.$("#chat-form .send-button").disabled,true);
  const composer = createComposer({...f, executeChatMessage:assert.fail, toast:()=>{}});
  await composer.sendChat({preventDefault(){},currentTarget:f.$("#chat-form")});
  assert.equal(f.input.value,"帮我拟一个审批意见");
  taskButton(f,"切回此事项").events.click();
  assert.equal(f.$("#chat-form .send-button").disabled,false);
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context,focus:1,skipMemory:true});
  assert.equal(f.input.value,"帮我拟一个审批意见");
});

test("pending tasks remain separate on refresh and never enter a different conversation or cleared epoch", async () => {
  for (const change of [{activeId:"b"},{epoch:2}]) {
    const f=await fixture(signedTasks());
    f.ui.render();
    taskButton(f,"切回此事项").events.click();
    typeDraft(f,"只给 A");
    f.$("#skip-memory").checked=true;
    taskButton(f,"切回此事项",1).events.click();
    typeDraft(f,"只给 B");
    f.state.composerAttachments=[{sharedConversation:"a"}];
    f.data={...signedTasks(8,"a1",change.epoch||1),activeId:change.activeId||"a"};
    assert.equal(await f.ui.refresh(),false);
    assert.equal(await f.ui.refresh(),false);
    f.approvals.push(false,true);
    await f.ui.load(f.scope);
    assert.equal(f.state.conversationBlocked,true);
    assert.equal(f.input.value,"只给 B");
    await f.ui.load(f.scope);
    f.ui.sync();
    f.ui.render();
    assert.equal(f.state.conversationBlocked,false);
    assert.equal(f.input.value,"");
    assert.deepEqual(f.state.composerAttachments,[]);
    assert.deepEqual(f.ui.turn.selection(),f.data.context);
    taskButton(f,"切回此事项").events.click();
    assert.equal(f.input.value,"");
    assert.equal(f.$("#skip-memory").checked,false);
  }
});

test("when an implicit context cannot be rebound, preserve the text but never choose the new last task", async () => {
  const f=await fixture(signedTasks());
  f.ui.render();
  typeDraft(f,"对 B 的要求");
  f.data=signedTasks(8);
  f.data.messages.push({...active.messages[1],seq:6});
  f.data.context.seen.push([3,"other"]);
  await f.ui.savePreference(null);
  assert.equal(f.ui.turn.selection(),null);
  assert.equal(f.$("#chat-form .send-button").disabled,true);
  taskButton(f,"切回此事项",1).events.click();
  assert.equal(f.input.value,"对 B 的要求");
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context,focus:2});
  const exit=descendants(f.$("#composer-context")).find(el=>el.textContent==="取消关联");
  exit.events.click();
  typeDraft(f,"独立问题");
  f.data=signedTasks(9);
  await f.ui.savePreference({disabled:true});
  assert.deepEqual(f.ui.turn.selection(),{...f.data.context,detached:true});
  assert.equal(f.input.value,"独立问题");
});

test("rechecking the same web presentation retries only its receipt and stops on stale views or after two retries", async () => {
  const f=await fixture(signedTasks());
  const queue=[];
  f.scope.child=()=> {
    let active=true;
    return {current:()=>active,dispose:()=>{active=false;},timeout:fn=>queue.push(fn)};
  };
  f.postError=Object.assign(new Error("offline"),{status:503});
  f.ui.render();
  await Promise.resolve();
  assert.equal(queue.length,1);
  const old=queue.shift();
  f.data=signedTasks(7,"a2");
  await f.ui.refresh();
  await old();
  assert.equal(f.posts.length,2);
  await queue.shift()();
  await queue.shift()();
  assert.equal(queue.length,0);
  assert.equal(f.posts.length,4);
  for(const request of f.posts.slice(1)) {
    assert.deepEqual(request,{action:"present",expectedRevision:7,context:f.data.context});
  }
  f.ui.render();
  assert.equal(f.posts.length,4);
  assert.match(f.warnings.at(-1),/展示记录/);
  assert.deepEqual(f.sends,[]);
});

test("explicit skill quote offers a lookup of the referenced source without resending the text", async () => {
  const data=signedTasks();
  data.messages[1].contextUsage={quoteSource:2};
  const f=await fixture(data);
  f.$("#conversation-history").showModal=()=>{};
  f.ui.render();
  await taskButton(f,"已引用第 2 条回复").events.click();
  assert.deepEqual(f.posts.at(-1),{action:"history",conversationId:"a",expectedRevision:7,before:2});
  assert.deepEqual(f.sends,[]);
});

test("only the matching Central receipt can move a focused tab to the requested original row", async () => {
  const f = await fixture(signedTasks());
  f.ui.render();
  taskButton(f, "切回此事项", 1).events.click();
  await f.ui.turn.sent("attempt-1");
  const state = signedTasks();
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode('["attempt-1"]'));
  const wanted = Buffer.from(digest).toString("hex");
  function receipt(taskSwitch) {
    return {...state, context:{viewId:"changed",seen:[...state.context.seen,[3,"a3"]]},
      messages:[...state.messages,{...state.messages[0],seq:6,contextUsage:{taskSwitch}}]};
  }
  f.data = receipt("a different request");
  await f.ui.refresh();
  assert.equal(f.ui.turn.selection().focus, 2);
  f.data = receipt(wanted);
  await f.ui.refresh();
  assert.equal(f.ui.turn.selection().focus, 3);
  assert.equal(f.input.value,"");
});

test("quoting a single historical record binds both rendered windows without extending the quote", async () => {
  const state = signedTasks();
  state.context = {...state.context, viewProtocol:2, window:0, taskRevision:3};
  state.messages[1].contextUsage={quoteSource:20};
  const f = await fixture(state);
  const history=f.$("#conversation-history");
  history.showModal=()=>{ history.open=true; };
  history.close=()=>{ history.open=false; };
  f.respond = body => {
    if (body.action==="history") return {...state,
      messages:[{...state.messages[0],seq:18},{...state.messages[1],seq:20}],
      context:{...state.context,viewId:"old",window:11,seen:[[9,"other"],[10,"quoted"]]}};
    assert.equal(body.action,"present");
    const {page,sequence,visible}=body.render;
    const seen=body.context.seen.filter(([n])=>visible.includes(n));
    return {recorded:true,rendered:{...body.context,page,sequence,seen,viewId:"ack-"+sequence}};
  };
  f.ui.render();
  await taskButton(f,"已引用第 20 条回复").events.click();
  assert.equal(history.open,true);
  const quote=descendants(f.$("#history-page")).find(n=>n.tag==="button" && n.textContent==="引用这条");
  quote.events.click();
  const selected=await f.ui.turn.prepare();
  assert.equal(selected.reply,10);
  assert.equal(selected.viewId,"ack-1");
  assert.equal(selected.quotation.viewId,"ack-2");
  assert.deepEqual(selected.seen,state.context.seen);
  assert.deepEqual(selected.quotation.seen,[[10,"quoted"]]);
  assert.equal(selected.page,selected.quotation.page);
  assert.deepEqual(f.posts.filter(r=>r.action==="present").map(r=>r.render.visible),[[1,2],[10]]);
});

test("shared business cards open the latest verified item directly and never replay a stale selection", async t => {
  const data = signedTasks();
  const task = {...data.messages[0].task, cardRevision:"v1",
    card:{action:"open", label:"核对请假申请", progress:"第 1/2 项 · 原清单第 3 项"}};
  data.messages = data.messages.map(m => ({...m, task:{...task}}));
  const f = await fixture(data);
  const opened = [], closed = [];
  const originalOpen = globalThis.open;
  t.after(() => { globalThis.open = originalOpen; });
  globalThis.open = () => ({location:{replace:value=>opened.push(value)}, close:()=>closed.push(true)});
  f.ui.render();
  const button = taskButton(f, "核对请假申请");
  assert.ok(button && !taskButton(f, "核对请假申请", 1));
  assert.ok(taskButton(f,"查看详情") && !taskButton(f,"继续原任务"));
  assert.doesNotMatch(f.$("#chat-messages").textContent,/ABC12345|DEF12345/);
  f.respond = () => ({url:"https://fixture.invalid/card"});
  await button.events.click();
  assert.deepEqual(f.posts.at(-1),{action:"openCard",expectedRevision:7,conversationId:"a",ticket:2,context:data.context});
  assert.deepEqual(opened,["https://fixture.invalid/card"]);
  assert.deepEqual(f.sends,[]);
  f.respond = () => {
    f.state.conversation.messages.at(-1).task.cardRevision = "v2";
    return {url:"https://fixture.invalid/obsolete"};
  };
  await button.events.click();
  assert.equal(opened.length,1);
  assert.equal(closed.length,1);
  assert.equal(publicCommand("办理清单 abc12345 第 2、4 项待办"),"办理第 2、4 项待办");
  assert.equal(publicCommand("继续原任务 ABC12345"),"继续原任务");
});

test("business navigation selects a verified conversation and never carries a draft or command", async () => {
  const f = await fixture({...active, messages:[
    {...active.messages[1], businessOrigins:[{id:"b",created:1788000000}]},
  ]});
  f.ui.render();
  const open = descendants(f.$("#chat-messages")).find(n => n.tag === "button" && n.textContent.startsWith("查看原会话 · 网页"));
  f.input.value = "保留草稿";
  await open.events.click();
  assert.deepEqual(f.posts, []);
  assert.equal(f.input.value, "保留草稿");
  f.input.value = "";
  await open.events.click();
  assert.equal(f.posts[0].action, "select");
  assert.equal(f.posts[0].conversationId, "b");
  assert.deepEqual(f.sends, []);
});

function unified(activeId, revision, epoch=1) {
  return {...active, revision, activeId, access:"active", epoch, messages:[],
    capabilities:{unified:1,pages:1}, conversations:active.conversations.map(row=>({...row,epoch}))};
}

test("a legacy tab negotiates the newly advertised protocol before refreshing the directory",async()=>{
  const f = await fixture({revision:0,activeId:null,conversations:[],endpoints:[],messages:[],
    capabilities:{pages:1,directory:1},recentDirectory:{items:[]}});
  try {
    const webPage=f.state.webPage;
    assert.ok(webPage);
    const capabilities={pages:1,directory:1,unified:1};
    f.data={revision:0,activeId:null,conversations:[],endpoints,messages:[],capabilities};
    const upgraded={...f.data,revision:1,access:"empty",recentDirectory:{items:[]}};
    f.respond=body=>body.action==="page" ? upgraded : {items:[]};
    f.posts.length=0;
    assert.equal(await f.ui.refresh(),true);
    assert.deepEqual(f.posts,[{action:"page",webPage,headProtocol:1}]);
    assert.equal(f.state.conversation.activeId,"draft");
    assert.equal(f.state.hostBlocked,false);
    f.data={...upgraded,recentDirectory:{items:[]}};
    assert.equal(await f.ui.refresh({refreshDirectory:true}),true);
    assert.equal(f.posts.length,1);
  } finally {f.scope.dispose();}
});

test("a failed upgrade cannot adopt the incomplete view or resend the previous message",async()=>{
  const f=await fixture({...active,capabilities:{pages:1,directory:1},recentDirectory:{items:[]}});
  try {
    const original=f.state.conversation;
    f.data={...active,capabilities:{pages:1,directory:1,unified:1}};
    f.postError=new Error("failed");
    f.input.value="未发送";
    assert.equal(await f.ui.refresh(),false);
    assert.equal(f.state.conversation,original);
    assert.equal(f.input.value,"未发送");
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});

test("a page follows the account selection without sending its draft to the other topic",async()=>{
  const f=await fixture(unified("a",7));
  try {
    assert.equal(f.posts[0].headProtocol,1);
    assert.deepEqual(conversationSelection(f.state.conversation),{conversation:{id:"a",revision:7,epoch:1}});
    f.input.value="核对补签";
    f.state.composerAttachments=[{name:"草稿附件"}];
    f.data=unified("b",8);
    await f.ui.followSelection();
    assert.equal(f.state.conversation.activeId,"b");
    assert.equal(f.input.value,"");
    assert.deepEqual(f.state.composerAttachments,[]);
    f.input.value="其他话题";
    f.data=unified("a",9);
    await f.ui.followSelection();
    assert.equal(f.input.value,"核对补签");
    assert.equal(f.state.composerAttachments[0].name,"草稿附件");
    f.data=unified("b",8);
    await f.ui.followSelection();
    assert.equal(f.state.conversation.activeId,"a","late selection cannot rewind");
    f.data=unified("a",10,2);
    await f.ui.followSelection();
    assert.equal(f.input.value,"","clearing an epoch invalidates local drafts");
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});

test("a page does not redirect or detach an unacknowledged send",async()=>{
  const f=await fixture(unified("a",1));
  try {
    f.state.activeStreams.set("pending",{durable:false});
    f.state.activeView="chat";
    f.data=unified("b",2);
    await f.ui.followSelection();
    assert.equal(f.state.conversation.activeId,"a");
    assert.deepEqual(f.reloads,[]);
    f.state.activeStreams.get("pending").durable=true;
    await f.ui.followSelection();
    assert.deepEqual(f.reloads,[]);
    assert.equal(f.state.conversation.activeId,"b");
    assert.equal(f.state.activeStreams.size,0);
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});

test("a late reply refreshes its own thread without losing an unsent draft",async()=>{
  const f=await fixture({...unified("a",2),activity:"queued"});
  try {
    f.input.value="留在当前会话";
    f.data={...f.data,activity:"answered",messages:active.messages};
    await f.ui.followSelection();
    assert.equal(f.state.conversation.messages.length,3);
    assert.equal(f.input.value,"留在当前会话");
    assert.deepEqual(f.reloads,[]);
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});

test("remote follow notifies when parking a draft, pauses while memory dialog is open, and renders friendly pending host", async () => {
  const f = await fixture({...unified("a", 3), pendingTurns:[{instance:"pi1", state:"running", ticket:1}]});
  try {
    f.state.hostChoices = {default_instance_id:"pi1", items:[{instance_id:"pi1", display_name:"办公室 Pi"}]};
    f.ui.render();
    assert.match(f.$("#chat-messages").textContent, /办公室 Pi · 正在后台处理/);
    assert.doesNotMatch(f.$("#chat-messages").textContent, /pi1 ·/);
    // When memory modal is open, background 1.2s followSelection must not disrupt it.
    f.$("#memory-panel").open = true;
    f.data = unified("b", 4);
    await f.ui.followSelection();
    assert.equal(f.state.conversation.activeId, "a");
    // Once closed, remote switch parks the draft and notifies the user cleanly.
    f.$("#memory-panel").open = false;
    f.input.value = "正在编辑的草稿";
    await f.ui.followSelection();
    assert.equal(f.state.conversation.activeId, "b");
    assert.equal(f.input.value, "");
    assert.match(f.warnings.at(-1), /原草稿已暂存/);
  } finally { f.scope.dispose(); }
});

test("unified choose state renders guidance card and marks notice with warn tone", async () => {
  const f = await fixture({...unified(null, 5), access:"choose", activeId:null});
  try {
    f.ui.sync();
    f.ui.render();
    assert.equal(f.$("#conversation-notice").dataset.tone, "warn");
    assert.match(f.$("#chat-messages").textContent, /请选择要继续的会话/);
  } finally { f.scope.dispose(); }
});

test("host switching disables send button, marks form switching, and surfaces toast instead of silent drop", async () => {
  const f = await fixture();
  try {
    const form = f.$("#chat-form");
    form.dataset = {};
    const sendButton = f.$("#chat-form .send-button");
    f.state.hostChanging = Symbol("switching");
    f.ui.sync();
    assert.equal(form.inert, true);
    assert.equal(form.dataset.switching, "1");
    assert.equal(sendButton.disabled, true);
    f.input.value = "切宿主时的草稿";
    const notices = [];
    const composer = createComposer({
      state: f.state,
      toast: (msg, isErr) => notices.push([msg, isErr]),
      executeChatMessage: () => assert.fail("blocked send must not dispatch"),
    });
    await composer.sendChat({preventDefault(){}, currentTarget: form});
    assert.equal(f.input.value, "切宿主时的草稿");
    assert.ok(notices.some(([msg, isErr]) => isErr && /切换宿主/.test(msg)));
    f.state.hostChanging = null;
    f.ui.sync();
    assert.equal(form.inert, false);
    assert.equal(form.dataset.switching, undefined);
    assert.equal(sendButton.disabled, false);
  } finally { f.scope.dispose(); }
});

test("head BroadcastChannel uses camelCase accountId and closes cleanly on reset", async () => {
  const OriginalBroadcastChannel = globalThis.BroadcastChannel;
  const created = [];
  class FakeBroadcastChannel {
    constructor(name) {
      this.name = name;
      this.messages = [];
      this.closed = false;
      this.unreffed = false;
      this.onmessage = null;
      created.push(this);
    }
    unref() { this.unreffed = true; }
    postMessage(data) { this.messages.push(data); }
    close() { this.closed = true; }
  }
  globalThis.BroadcastChannel = FakeBroadcastChannel;
  try {
    const f = await fixture(unified("a", 3));
    try {
      f.state.account = {accountId: "acct-camel"};
      f.ui.sync();
      assert.equal(created.length, 1);
      assert.equal(created[0].name, "agentbridge-workspace-head");
      assert.equal(created[0].unreffed, true);
      f.ui.broadcastHead({revision: 4, activeId: "b", epoch: 1, access: "ok", activity: "idle"});
      assert.deepEqual(created[0].messages, [{
        accountId: "acct-camel",
        revision: 4,
        activeId: "b",
        epoch: 1,
        access: "ok",
        activity: "idle",
      }]);
      f.ui.reset();
      assert.equal(created[0].closed, true);
    } finally {
      f.scope.dispose();
    }
  } finally {
    globalThis.BroadcastChannel = OriginalBroadcastChannel;
  }
});

test("host-switch preserves connected toasts across keepShared reset and surfaces inline switching notice", async () => {
  const {createFeedback} = await import("../agentbridge/workspace/static/workspace_feedback.mjs");
  const document = createDocument();
  const region = document.createElement("div");
  const state = {toasts: new Map()};
  const lifecycle = createLifecycle();
  let currentScope = lifecycle.scope();
  const fb = createFeedback({
    document,
    $: sel => (sel === "#toast-region" ? region : document.createElement("div")),
    state,
    lifecycle,
    getScope: () => currentScope,
  });
  fb.toast("正在切换宿主，请稍候再发送。", true, "send-blocked");
  assert.equal(region.children.length, 1);
  const toastNode = region.children[0];
  Object.defineProperty(toastNode, "isConnected", {get: () => region.children.includes(toastNode), configurable: true});

  // Simulate enterWorkspace(account, sharedChoices) disposing old sessionScope and preserving toasts.
  currentScope.dispose();
  currentScope = lifecycle.scope();
  fb.preserveToasts(currentScope);
  assert.equal(region.children.length, 1);
  assert.equal(state.toasts.get("send-blocked"), toastNode);

  // Full reset (keepShared=false) clears both DOM and Map.
  fb.clearToasts();
  assert.equal(region.children.length, 0);
  assert.equal(state.toasts.size, 0);
  currentScope.dispose();

  // Inline switching notice appears in #conversation-notice while hostChanging is set, keeping form.inert=true.
  const f = await fixture(unified("a", 3));
  f.state.hostChanging = Symbol("switching");
  f.ui.sync();
  assert.equal(f.$("#chat-form").inert, true);
  assert.equal(f.$("#conversation-notice").hidden, false);
  assert.match(f.$("#conversation-notice").textContent, /正在切换宿主/);
  f.state.hostChanging = null;
  f.ui.sync();
  assert.equal(f.$("#chat-form").inert, false);
  f.scope.dispose();
});

test("provisional shared delta preview resets cleanly and is cleared on stream error or abort", async () => {
  for (const outcome of ["reset", "error", "eof"]) {
    const f = await fixture();
    const {state, document, $, scope} = f;
    const newNode = document.createElement;
    document.createElement = tag => {
      const node = newNode(tag);
      node.prepend = item => node.insertBefore(item, node.children[0]);
      node.classList.remove = value => { node.className = node.className.replace(value, ""); };
      Object.defineProperties(node, {
        isConnected: {get: () => Boolean(node.parentNode)},
        lastElementChild: {get: () => node.children.at(-1)},
      });
      return node;
    };
    const progress = createChatProgress({
      state, document, $, scrollChat() {}, attachDispatchCancel() {},
      scheduleChatRefresh() {}, renderMarkdown: (node, text) => { node.textContent = text; },
    });
    const events = [
      ["accepted", {runId: "host-provisional"}],
      ["chat", {runId: "host-provisional", state: "delta", text: "半截未审核预览", provisional: true}],
    ];
    if (outcome === "reset") {
      events.push(["chat", {runId: "host-provisional", state: "delta", text: "", provisional: true, provisionalReset: true}]);
      events.push(["chat", {runId: "host-provisional", state: "final", text: "最终权威回答"}]);
    } else if (outcome === "error") {
      events.push(["chat", {runId: "host-provisional", state: "error", text: "运行中止"}]);
    }
    const stream = createChatStream({
      ...progress, state, getScope: () => scope, attachDispatchCancel() {},
      agentFailureMessage: text => text, renderRunFailure: () => assert.fail("shared should not call private renderRunFailure"),
      fetchChatStreamResponse: async () => new Response(events.map(([kind, data]) =>
        `event: ${kind}\ndata: ${JSON.stringify(data)}\n\n`).join("")),
    });
    const call = stream.consumeChatStream({
      message: "测试", idempotencyKey: "req-prov", hostSelection: {conversation: {id: "a", revision: 7}},
    });
    if (outcome === "reset") {
      await call;
      assert.match($("#chat-messages").textContent, /最终权威回答/);
      assert.doesNotMatch($("#chat-messages").textContent, /半截未审核预览/);
    } else {
      await assert.rejects(call);
      assert.equal(state.liveMessages.size, 0);
      assert.doesNotMatch($("#chat-messages").textContent, /半截未审核预览/);
    }
    scope.dispose();
  }
});

test("a deferred head push follows the authoritative view when the final dialog closes", async () => {
  for (const selector of ["#memory-panel", "#conversation-history", "#thread-edit", "#thread-defaults", "#conversation-panel"]) {
    const f = await fixture(unified("a", 1));
    try {
      const dialog = f.$(selector);
      f.state.conversationStreamOpen = true;
      f.input.value = "原会话未发的草稿";
      dialog.open = true;
      f.data = unified("b", 2);
      await f.ui.handleHeadEvent(f.data);
      await f.ui.handleHeadEvent(unified("a", 3));
      assert.equal(f.state.conversation.revision, 1);
      assert.equal(f.input.value, "原会话未发的草稿");
      const second = f.$("#conversation-history");
      if (dialog !== second) second.open = true;
      dialog.open = false;
      f.data = unified("b", 4);
      await dialog.events.close();
      if (dialog !== second) {
        assert.equal(f.state.conversation.revision, 1);
        second.open = false;
        await second.events.close();
      }
      assert.equal(f.state.conversation.activeId, "b");
      assert.equal(f.state.conversation.revision, 4);
      assert.equal(f.input.value, "");
      f.data = unified("a", 5);
      await dialog.events.close();
      assert.equal(f.state.conversation.revision, 4, "no repeat refresh on a clean close");
      await f.ui.handleHeadEvent(f.data);
      assert.equal(f.input.value, "原会话未发的草稿");
      assert.deepEqual(f.sends, []);
    } finally { f.scope.dispose(); }
  }
});

test("a dialog opening during an in-flight read postpones the switch until close", async () => {
  const f = await fixture(unified("a", 1));
  try {
    f.data = unified("b", 2);
    const reading = f.ui.handleHeadEvent(f.data);
    const dialog = f.$("#memory-panel");
    dialog.open = true;
    await reading;
    assert.equal(f.state.conversation.activeId, "a");
    dialog.open = false;
    await dialog.events.close();
    assert.equal(f.state.conversation.activeId, "b");
  } finally { f.scope.dispose(); }
});

test("deferred updates stay scoped to the original account and page, and coalesce while busy", async () => {
  for (const stop of ["none", "account", "page", "reset", "blocked", "disposed"]) {
    const f = await fixture(unified("a", 1));
    try {
      const timers = [];
      f.scope.timeout = fn => timers.push(fn);
      f.state.hostChanging = true;
      f.data = unified("b", 2);
      await f.ui.handleHeadEvent(f.data);
      await f.ui.handleHeadEvent(f.data);
      assert.equal(timers.length, 1);
      f.state.hostChanging = false;
      if (stop === "account") f.state.account = {};
      if (stop === "page") f.state.webPage = "new-page";
      if (stop === "blocked") f.state.conversationBlocked = true;
      if (stop === "reset") f.ui.reset();
      if (stop === "disposed") f.scope.dispose();
      await timers[0]();
      assert.equal(f.state.conversation?.activeId, stop === "none" ? "b" : stop === "reset" ? undefined : "a");
      assert.deepEqual(f.sends, []);
    } finally { f.scope.dispose(); }
  }
});

test("a local selection uses the confirmed view without reloading the workspace or leaking drafts",async()=>{
  const f=await fixture(unified("a",7));
  try {
    const tasks=f.state.tasks=[{id:"keep"}];
    f.input.value="保留在甲";
    f.$("#thread-query").value="查找";
    f.respond=body=>{
      assert.equal(f.$("#chat-form").inert,true);
      assert.equal(body.action,"select");
      assert.equal(body.expectedRevision,f.state.conversation.revision);
      return unified(body.conversationId,body.expectedRevision+1);
    };
    const selected=await f.ui.directory.navigate({id:"b",epoch:1});
    assert.equal(selected.activeId,"b");
    assert.equal(f.input.value,"");
    assert.equal(f.$("#chat-form").inert,false);
    assert.equal(f.$("#thread-query").value,"查找");
    assert.equal(f.state.tasks,tasks);
    await f.ui.directory.navigate({id:"a",epoch:1});
    assert.equal(f.input.value,"保留在甲");
    assert.deepEqual(f.reloads,[]);
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});

test("switching a unified page host updates the empty card in place after one cursor check",async()=>{
  const f=await fixture(unified("a",7));
  try {
    const source=readFileSync(new URL("../agentbridge/workspace/static/workspace.js",import.meta.url),"utf8");
    const code=source.slice(source.indexOf("async function changeDefaultHost("),source.indexOf("async function reloadHostWorkspace("));
    const select=f.$("#workspace-host");
    const chat=f.$("#chat-messages");
    f.state.activeView="chat";
    f.state.hostChoices.items=[{instance_id:"pi1",display_name:"Pi"},{instance_id:"nano1",display_name:"NanoBot"}];
    f.ui.render();
    assert.match(chat.textContent,/当前宿主：Pi · 已接入本人 Telegram 入口/);
    const before=f.reads;
    select.value="nano1";
    f.input.value="核对后再发送";
    select.focus();
    const bindings={state:f.state,$:f.$,sessionScope:f.scope,conversations:f.ui,loadGatewayStatus(){},
      showHostChoices:choices=>{
        const card=chat.children[0];
        f.state.hostChoices=choices;
        select.value=choices.default_instance_id;
        f.ui.sync();
        assert.equal(chat.children[0],card);
      }};
    const change=new Function(...Object.keys(bindings),code+"\nreturn changeDefaultHost;")(...Object.values(bindings));
    await change();
    assert.equal(f.state.pageHost,"nano1");
    assert.equal(f.state.hostChoices.default_instance_id,"nano1");
    assert.match(chat.textContent,/当前宿主：NanoBot · 已接入本人 Telegram 入口/);
    assert.doesNotMatch(chat.textContent,/当前宿主：Pi/);
    assert.equal(f.reads,before+1);
    assert.equal(f.document.activeElement,f.input);
    assert.equal(f.input.value,"核对后再发送");
    assert.equal(f.state.conversation.activeId,"a");
    assert.deepEqual(f.reloads,[]);
    assert.deepEqual(f.sends,[]);
  } finally {f.scope.dispose();}
});


test("a provisional composer only changes this turn, never the conversation preference", async () => {
  const f = await fixture();
  f.state.conversation = {...f.state.conversation, create:{}, activeId:"draft",
    conversations:[{id:"draft",epoch:0,available:true,endpointIds:["w1"]}]};
  const {picker,save} = skillControls(f);
  await picker.expand({disabled:true});
  assert.equal(f.$("#composer-skill-default").hidden, true);
  await save();
  assert.deepEqual(f.posts, []);
  assert.deepEqual(f.state.composerSkillChoice, {disabled:true});
  assert.equal(f.state.conversationBlocked, false);
});

test("conversation sends carry the observed preference without changing head revision", () => {
  const current = withSetting({disabled:true}, 7);
  current.conversations[0].preferenceRevision="observed";
  assert.equal(conversationSelection(current).conversation.preferenceRevision, "observed");
  assert.equal(conversationSelection({...current, create:{}}).conversation.preferenceRevision, undefined);
});

test("a verified weekly draft has an editable local copy, outside chat inputs and receipts", async () => {
  const data = signedTasks();
  const text = "周报草稿 · 合成\n进展 〔依据 1〕";
  const read = {matching:1,start_date:"2026-08-24",end_date_exclusive:"2026-08-31"};
  data.messages = [true,false].map((weeklyDraft, i) => ({...active.messages[1],seq:i*2+2,text,
    skill:{id:"log-review", profile:"review", read:{...read,weeklyDraft}}}));
  const f = await fixture(data);
  f.ui.render();
  const chat = f.$("#chat-messages");
  const areas = descendants(chat).filter(n => n.tag === "textarea");
  assert.equal(areas.length, 1);
  assert.equal(areas[0].value, text);
  areas[0].value = "手动修改";
  const writes = [];
  const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis,"navigator",{configurable:true,value:{clipboard:{writeText:v=>writes.push(v)}}});
  try {
    const copy = taskButton(f,"复制修改稿");
    await copy.events.click();
    assert.deepEqual(writes,["手动修改"]);
    assert.equal(f.input.value,"");
    assert.equal(f.data.messages[0].text,text);
    f.data = {...data, messages:[],revision:8};
    await f.ui.refresh();
    assert.equal(descendants(chat).includes(areas[0]),false);
    await copy.events.click();
    assert.deepEqual(writes,["手动修改"]);
    assert.deepEqual(f.sends,[]);
  } finally {
    if (nav) Object.defineProperty(globalThis, "navigator", nav);
    else delete globalThis.navigator;
  }
});

const retryText = "只使用技能 ID：log-review@1.0.0，模式：review，来源：synthetic_logs，请求：请总结人员编号17在2026-08-30的工作日志。";
function emptyRead() {
  const data = signedTasks();
  const read = {matching:0, capability:"database.logs.query",start_date:"2026-08-30",end_date_exclusive:"2026-08-31"};
  data.messages = [{...active.messages[1], text:"另一个来源，人员编号99", logRetry:retryText,
    skill:{id:"log-review", profile:"review", read}}];
  return data;
}

test("an empty read only fills editable verified fields, without selecting a quote or sending", async () => {
  const f = await fixture(emptyRead());
  f.ui.render();
  const action = taskButton(f, "修改条件后再查");
  await action.events.click();
  assert.equal(f.input.value, retryText);
  assert.equal(f.state.hasTurnDraft, true);
  assert.deepEqual(f.sends, []);
  assert.equal(f.state.composerSkillChoice, undefined);
  assert.ok(f.posts.every(post => post.action === "present"));
  f.input.value = "自己编辑的条件";
  f.input.events.input();
  await action.events.click();
  assert.equal(f.input.value, "自己编辑的条件");
  assert.deepEqual(f.sends, []);
});

test("an empty retry rechecks the account view and refuses a stale or concurrently edited composer", async () => {
  for (const situation of ["withdrawn","typing","other","version","attachment","choice","quote"]) {
    const f = await fixture(emptyRead());
    f.ui.render();
    const action = taskButton(f, "修改条件后再查");
    if (situation === "withdrawn") f.data = {...f.data,messages:[]};
    if (situation === "other") f.data = {...f.data,activeId:"b"};
    if (situation === "version") f.data = {...f.data,context:{...f.data.context,seen:[[1,"newer"]]}};
    if (situation === "attachment") f.state.composerAttachments = [{}];
    if (situation === "choice") f.state.composerSkillChoice = {skill_id:"issue-tracking"};
    if (situation === "quote") taskButton(f,"引用这条").events.click();
    const click = action.events.click();
    if (situation === "typing") f.input.value = "新草稿";
    await click;
    assert.equal(f.input.value, situation === "typing" ? "新草稿" : "", situation);
    assert.deepEqual(f.sends, []);
    assert.ok(f.warnings.length > 0);
  }
});

test("withdrawn retry instructions disappear without deleting user edits", async () => {
  for (const {edit,revision} of [{edit:false,revision:7},{edit:false,revision:8},{edit:true,revision:7}]) {
    const f = await fixture(emptyRead());
    f.ui.render();
    const action = taskButton(f, "修改条件后再查");
    await action.events.click();
    assert.equal(f.input.value, retryText);
    if (edit) f.input.value="本人修改";
    f.data = {...f.data, messages:[], revision};
    await f.ui.refresh();
    assert.equal(f.input.value, edit ? "本人修改" : "");
    await action.events.click();
    assert.equal(f.input.value, edit ? "本人修改" : "");
    assert.deepEqual(f.sends, []);
  }
});

test("an isolated last page, nonempty read or comment cannot offer an empty-log retry", async () => {
  for (const key of ["lastPage","nonempty","comments","history"]) {
    const data = emptyRead(), row = data.messages[0];
    if (key === "lastPage") delete row.logRetry;
    if (key === "nonempty") row.skill.read.matching=1;
    if (key === "comments") row.skill.read.capability="database.comments.analyze";
    if (key === "history") row.readOnlyHistory=true;
    const f = await fixture(data);
    f.ui.render();
    assert.equal(taskButton(f,"修改条件后再查"), undefined, key);
  }
});

test("a frozen confirmation renders every row as text under the same actionable item", async () => {
  const summary = Array.from({length:12}, (_, i) => "时段 " + (i+1) + " <原范围>").join("\n");
  const item = {actionId:"frozen", kind:"confirm", position:0, proof:"one", revision:1,
    expires:Date.now()/1000+120, state:"waiting", title:"启动计划", overview:"窗口共 12 项", summary};
  const f = await fixture({...active, messages:[{...active.messages[1], items:[item]}]});
  f.ui.render();
  const chat = f.$("#chat-messages");
  assert.match(chat.textContent, /窗口共 12 项/);
  const details = descendants(chat).find(n => n.tag === "details" && n.textContent.includes("逐项核对"));
  assert.ok(details && details.textContent.endsWith(summary));
  assert.equal(descendants(details).some(n => n.tag === "button"), false);
});

test("the model answer and each independently rendered action keep their own position, receipt and proof", async t => {
  const items = ["card", "card", "login", "file", "confirm", "confirm"].map((kind, i) => ({
    actionId:"action-"+i, kind, proof:"proof-"+i, position:i * 1000, revision:i+1, expires:Date.now()/1000+120,
    state:"waiting", title:"操作"+i, summary:"范围"+i,
    ...(kind === "card" ? {task:{taskId:"task-"+i, title:"同名申请", code:"ABCDEF0"+i, canCancel:true,
      card:{action:"open", label:"填写并核对"}}} : {}),
    ...(kind === "file" ? {toolFiles:[{id:"file", name:"合成.csv", bytes:1}]} : {}),
  }));
  const refs = items.map(a=>[1, a.actionId, a.position, a.revision, a.proof]);
  const message = {...active.messages[1], items};
  const context = {viewProtocol:2, window:0, taskRevision:1, viewId:"signed", seen:[[1,"version"]], items:refs};
  const f = await fixture({...active,messages:[message],context});
  const opened = [], original = globalThis.open;
  t.after(() => {globalThis.open=original;});
  globalThis.open = () => ({location:{replace:value=>opened.push(value)},close(){}});
  const downloads = [], create = f.document.createElement;
  f.document.createElement = tag => {
    const el = create(tag);
    if (tag === "a") el.click = () => downloads.push(el.download);
    return el;
  };
  const digest = "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d";
  f.respond = body => {
    if (body.action === "present") return {recorded:true, rendered:{...context, viewId:"presented",
      page:body.render.page, sequence:body.render.sequence}};
    if (body.action === "openCard") return {url:"https://fixture.invalid/open"};
    if (body.action === "toolFile") return {id:"file", filename:"合成.csv", sha256:digest, contentBase64:"AA=="};
    if (body.action === "toolFileAck") return {received:true};
    return {state:"rejected"};
  };
  f.ui.render();
  const chat = f.$("#chat-messages");
  assert.match(chat.textContent,/跨端回答.*同名申请.*同名申请.*范围2.*下载 合成.csv.*范围4.*范围5/);
  assert.doesNotMatch(chat.textContent,/proof-|task-|action-/);
  assert.deepEqual(f.posts[0].render.items,refs);
  await taskButton(f,"填写并核对",1).events.click();
  assert.equal(f.posts[1].actionId,"action-1");
  assert.equal(f.posts[1].context.viewId,"presented");
  assert.equal(opened.length,1);
  const timeout = globalThis.setTimeout;
  t.mock.method(globalThis, "setTimeout", (fn, ms) => ms === 30000 ? fn() : timeout(fn, ms));
  await taskButton(f,"下载 合成.csv").events.click();
  assert.deepEqual(downloads, ["合成.csv"]);
  assert.equal(f.posts[2].action, "toolFile");
  assert.equal(f.posts[2].proof, items[3].proof);
  assert.deepEqual(f.posts[3], {...f.posts[2], action:"toolFileAck", sha256:digest});
  const refuse = taskButton(f,"拒绝",1);
  await Promise.all([refuse.events.click(),refuse.events.click()]);
  const post = f.posts.filter(p=>p.action==="decideAction");
  assert.equal(post.length,1);
  assert.equal(post[0].decision,"reject");
  assert.deepEqual([post[0].ticket,post[0].actionId,post[0].position,post[0].revision,post[0].proof],refs[5]);
  assert.equal(post[0].context.viewId,"presented");
  assert.deepEqual(f.sends,[]);
});

test("native action items render submit/continue/restore/detail buttons, link item tasks, and respect hadToolActivity on failSend", async () => {
  const items = [
    {
      actionId: "a-submit", kind: "card", proof: "p1", position: 0, revision: 1, expires: Date.now() / 1000 + 120,
      state: "waiting", title: "提交单", summary: "金额：100",
      task: { taskId: "task-submit", title: "报销单", code: "AB000001", status: "waiting_user",
        canContinue: true, card: { action: "submit", label: "请确认提交" } },
    },
    {
      actionId: "a-restore", kind: "card", proof: "p2", position: 1000, revision: 1, expires: Date.now() / 1000 + 120,
      state: "waiting", title: "恢复单", summary: "可恢复",
      task: { taskId: "task-restore", title: "中断任务", code: "CD000002", status: "expired",
        canRestore: true, card: { action: "open", label: "核对" } },
    },
  ];
  const refs = items.map(a => [1, a.actionId, a.position, a.revision, a.proof]);
  const message = { ...active.messages[1], items };
  const context = { viewProtocol: 2, window: 0, taskRevision: 1, viewId: "signed", seen: [[1, "v1"]], items: refs };
  const f = await fixture({ ...active, messages: [message], context });
  f.respond = body => body.action === "present"
    ? { recorded: true, rendered: { ...context, viewId: "presented", page: body.render.page, sequence: body.render.sequence } }
    : {};
  f.ui.render();
  assert.ok(taskButton(f, "提交已授权事项"), "expected submit button on card item");
  assert.ok(taskButton(f, "恢复原任务"), "expected restore button on restorable item");
  assert.ok(taskButton(f, "查看详情"), "expected detail button on non-login item");
  await taskButton(f, "查看详情").events.click();
  assert.deepEqual(f.details, ["task-submit"]);
  f.approvals.push(true, true);
  await taskButton(f, "提交已授权事项").events.click();
  await taskButton(f, "恢复原任务").events.click();
  assert.deepEqual(f.posts.filter(p => p.action === "resumeItem").map(p => p.actionId), ["a-submit"]);
  assert.deepEqual(f.sends.map(s => s[0]), ["恢复原任务 CD000002"]);
  assert.equal(f.sends[0][8].focus, 1);
  assert.equal(linkedTask(f.state.conversation, "task-submit")?.taskId, "task-submit");
  assert.equal(linkedTask(f.state.conversation, "task-restore")?.taskId, "task-restore");

  // failSend should not restore composer draft if backend already ran tools (hadToolActivity).
  f.input.value = "";
  f.ui.failSend("k1", "不要自动回填", { details: { hadToolActivity: true } }, "失败");
  assert.equal(f.input.value, "");
  f.ui.failSend("k2", "需要自动回填", { details: {} }, "失败");
  assert.equal(f.input.value, "需要自动回填");
});

for (const phase of ["consumed", "unread", "unknown"])
test("stopped confirmation only restores a verified unread offer, " + phase, async () => {
  const item = {
    actionId:"a-detail", kind:"confirm", proof:"p-detail", position:0, revision:3,
    state:"completed", canSummarize:true, expires:Date.now()/1000+120, title:"已确认", summary:"读取正文",
  };
  const other = {...item, actionId:"a-other", position:1};
  const data = canSummarize => ({...active, messages:[{...active.messages[1], items:[{...item, canSummarize}, other]}],
    context:{viewProtocol:2, window:0, taskRevision:1, viewId:"v", seen:[[1,"v"]],
      items:[[1,item.actionId,0,3,item.proof],[1,other.actionId,1,3,other.proof]]}});
  const f = await fixture(data(true));
  f.ui.render();
  const button = i => taskButton(f, "整理本次确认结果", i);
  assert.ok(button(1));
  const before = f.reads;
  f.input.value = "保留草稿";
  f.data = data(phase === "unread");
  if (phase === "unknown") f.onRead = () => { throw new TypeError("offline"); };
  const read = f.ui.failSend("k", "", {code:"AGENT_RUN_ABORTED"}, "已停止", ["a-detail",3]);
  assert.ok(button(0));
  assert.equal(button(1), undefined);
  await read;
  assert.equal(f.reads, before + 1);
  assert.equal(Boolean(button(1)), phase === "unread");
  assert.ok(button(0));
  assert.equal(f.input.value, "保留草稿");
  assert.equal(f.sends.length, 0);
  assert.equal(f.posts.some(p => p.action === "decideAction"), false);
});

for (const phase of ["stale", "missing", "presented", "repaint", "invalidation-burst", "same-view", "host-changed", "draft", "internal"])
test("autoContinue requires the presented completion revision, " + phase, async () => {
  const items = [{
    internalRead:phase === "internal",
    actionId: "a-detail", kind: "confirm", proof: "p-detail", position: 0, revision: 1,
    expires: Date.now() / 1000 + 120, state: "waiting", title: "查看详情", summary: "读取正文",
  }];
  const refs = [[1, "a-detail", 0, 1, "p-detail"]];
  const message = { ...active.messages[1], items };
  const context = { viewProtocol: 2, window: 0, taskRevision: 1, viewId: "signed-v1", seen: [[1, "v1"]], items: refs };
  let composerSynced = 0;
  const f = await fixture({ ...active, messages: [message], context });
  const { createConversations: makeConv } = await import("../agentbridge/workspace/static/workspace_conversations.mjs");
  const probe = makeConv({
    document: f.document, $: f.$, state: f.state, api: async () => f.data, getScope: () => f.scope,
    reload() {}, messageElement() {}, switchView() {}, loadTaskDetail() {}, executeChatMessage() {},
    scrollChat() {}, saveReading() {}, restoreReading() {}, toast() {}, restoreComposer() {},
    resetComposer() {}, refreshPicker() {}, resetChat() {}, alignHost() {},
    syncComposer: () => { composerSynced++; },
  });
  probe.sync();
  assert.equal(composerSynced, 1);

  const presentedViewIds = [];
  let competing = 0;
  if (phase === "invalidation-burst") {
    // A foreground refresh and the other tabs' head events can supersede
    // every read requested immediately after the decision.
    f.onRead = () => {
      if (!competing && f.reads < 10) {
        competing++;
        void f.ui.refresh();
        competing--;
      }
    };
  }
  f.respond = body => {
    if (body.action === "present") {
      presentedViewIds.push(body.context.viewId);
      if (phase === "host-changed" && body.context.viewId === "signed-v3")
        f.state.hostChoices.default_instance_id = "nano1";
      if (phase === "same-view" && body.context.viewId === "signed-v3") {
        queueMicrotask(() => {
          f.state.conversation = {...f.data, context:{...f.data.context}};
          f.ui.render();
        });
      }
      if (phase === "repaint" && body.context.viewId === "signed-v3") {
        // A second workspace invalidation renders a fresh signed view during the receipt.
        queueMicrotask(() => queueMicrotask(() => {
          f.data = {...f.data, context:{...f.data.context, viewId:"repainted-v3"}};
          f.state.conversation = f.data;
          f.ui.render();
        }));
      }
      return { recorded: true, rendered: { ...body.context, viewId: "presented-" + body.context.viewId, page: body.render.page, sequence: body.render.sequence } };
    }
    if (body.action === "decideAction") {
      if (phase === "draft") f.state.composerAttachments = [{name:"另一张表"}];
      const doneItems = [{ ...items[0], state: "completed", canSummarize:true, revision: 3, proof: "p-detail-v3", title: "已确认的结果" }];
      const doneRefs = [[1, "a-detail", 0, 3, "p-detail-v3"]];
      f.data = {
        ...f.data,
        messages: [{ ...active.messages[1], items: doneItems }],
        context: { ...context, viewId: "signed-v3", items: doneRefs },
      };
      if (["stale","missing"].includes(phase)) f.data.context = {...context, items: phase === "stale" ? refs : []};
      return { state: "completed", autoContinue: true, resultRevision: 3 };
    }
    return {};
  };
  f.ui.render();
  await taskButton(f, phase === "internal" ? "确认材料并只读联查" : "确认执行").events.click();
  assert.equal(f.posts.filter(p => p.action === "decideAction").length, 1);
  if (["stale","missing","host-changed"].includes(phase)) return assert.equal(f.sends.length, 0);
  if (phase === "draft") {
    assert.equal(f.sends.length, 0);
    f.state.composerAttachments = [];
    await taskButton(f, "整理本次确认结果").events.click();
    assert.equal(f.posts.filter(p => p.action === "decideAction").length, 1);
    assert.equal(f.sends.length, 1);
    return assert.deepEqual(f.sends[0][8].confirmedItem, ["a-detail", 3]);
  }
  assert.deepEqual(f.sends[0]?.[8]?.confirmedItem, ["a-detail", 3]);
  assert.deepEqual(presentedViewIds, ["signed-v1", "signed-v3", ...(phase === "repaint" ? ["repainted-v3"] : [])]);
  assert.equal(f.sends.length, 1);
  if (phase === "internal") {
    assert.equal(f.sends[0][10], true);
    assert.match(f.sends[0][0], /内部只读联查.*不外发、不写入/);
  } else {
    assert.notEqual(f.sends[0][10], true);
    assert.match(f.sends[0][0], /已完成确认.*逐项完成原问题.*后续内容.*不要重复发起/);
  }
  assert.equal(f.sends[0][8].reply, 1);
  assert.equal(f.sends[0][8].viewId, phase === "repaint" ? "repainted-v3" : "signed-v3");
});

async function cancelFixture(overrides = {}) {
  const item = {actionId:"cancel-task", kind:"cancellation", position:0, proof:"p1", revision:1,
    expires:Date.now()/1000 + 120, state:"waiting", task:{title:"待核对", canCancel:true}, ...overrides};
  const data = {...active, messages:[{...active.messages[1], items:[item]}],
    context:{viewProtocol:2, window:0, viewId:"view-1", seen:[[1,"v1"]], items:[[1,item.actionId,0,1,item.proof]]}};
  const f = await fixture(data);
  f.writes = () => f.posts.filter(p => p.action === "cancelItem");
  f.decide = () => { throw Object.assign(new Error("changed"), {status:409,code:"CONVERSATION_CHANGED"}); };
  f.respond = body => body.action === "present"
    ? {recorded:true, rendered:{...body.context, viewId:"ack-" + body.context.viewId,
        page:body.render.page, sequence:body.render.sequence}}
    : f.decide(body);
  f.ui.render();
  return f;
}

test("blocked submission uses the rendered item after a second explicit click", async () => {
  const f = await cancelFixture({kind:"card", state:"completed", task:{title:"已核对", taskId:"original",
    code:"A1B2C3D4", status:"active", card:{action:"submit", label:"已授权，尚未提交"}}});
  f.approvals.push(false, true);
  f.decide = () => ({state:"queued"});
  const submit = taskButton(f, "提交已授权事项");
  await submit.events.click();
  assert.equal(f.posts.filter(p => p.action === "resumeItem").length, 0);
  await submit.events.click();
  const calls = f.posts.filter(p => p.action === "resumeItem");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].proof, "p1");
  assert.ok(calls[0].context.page);
  assert.deepEqual([...f.writes(), ...f.sends], []);
});

for (const read of ["same", "failed-then-renewed"])
test("cancelItem conflict replaces disabled controls only after refresh, never replays the decision: " + read, async () => {
  const f = await cancelFixture();
  const previous = taskButton(f, "确认取消原任务");
  const next = {...f.data, context:{...f.data.context, viewId:"view-2"}};
  if (read !== "same") f.data = null;
  await previous.events.click();
  assert.equal(previous.disabled, true);
  assert.equal(f.writes().length, 1);
  if (read !== "same") {
    assert.equal(taskButton(f, "确认取消原任务"), previous);
    f.data = next;
    assert.ok(await f.ui.refresh());
  }
  const current = taskButton(f, "确认取消原任务");
  assert.notEqual(current, previous);
  assert.ok(!current.disabled && !taskButton(f, "保留原任务").disabled);
  previous.disabled = false;
  await previous.events.click();
  assert.equal(f.writes().length, 1);
  f.decide = () => ({state:"completed"});
  await current.events.click();
  assert.deepEqual(f.writes().map(p => p.context.viewId), ["ack-view-1", read === "same" ? "ack-view-1" : "ack-view-2"]);
});

test("cancelItem conflict only accepts the newly presented version", async () => {
  const f = await cancelFixture();
  const previous = taskButton(f, "保留原任务");
  const row = f.data.messages[0];
  const item = {...row.items[0], revision:2, proof:"p2"};
  f.data = {...f.data, messages:[{...row, items:[item]}],
    context:{...f.data.context, viewId:"view-2", items:[[1,item.actionId,0,2,item.proof]]}};
  await previous.events.click();
  previous.disabled = false;
  await previous.events.click();
  assert.equal(f.writes().length, 1);
  f.decide = () => ({state:"completed"});
  await taskButton(f, "保留原任务").events.click();
  assert.deepEqual(f.writes().map(p => [p.revision,p.proof,p.decision]), [[1,"p1","reject"],[2,"p2","reject"]]);
});

test("cancelItem does not submit a replacement that lacks the matching rendered proof", async () => {
  const f = await cancelFixture();
  const row = f.data.messages[0];
  f.data = {...f.data, messages:[{...row, items:[{...row.items[0], proof:"p2", revision:2}]}],
    context:{...f.data.context, viewId:"stale-receipt"}};
  await taskButton(f, "确认取消原任务").events.click();
  await taskButton(f, "确认取消原任务").events.click();
  assert.equal(f.writes().length, 1);
});

test("cancelItem in flight and unknown outcomes stay locked across row replacement", async () => {
  const f = await cancelFixture();
  const pending = Promise.withResolvers();
  f.decide = () => pending.promise;
  const clicked = taskButton(f, "确认取消原任务").events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.writes().length, 1);
  for (const phase of ["pending","unknown"]) {
    const row = f.data.messages[0];
    f.data = {...f.data, messages:[{...row, items:[{...row.items[0],summary:phase}]}]};
    assert.ok(await f.ui.refresh());
    const other = taskButton(f, "保留原任务");
    assert.equal(other.disabled, true);
    await other.events.click();
    assert.equal(f.writes().length, 1);
    if (phase === "pending") {
      pending.resolve({state:"unknown"});
      await clicked;
    }
  }
});

function scopedOARead(overrides) {
  const item = {actionId:"oa-reader", kind:"confirm", position:0, proof:"proof-one", revision:1, state:"waiting",
    expires:Date.now()/1000+120, title:"OA 正文确认", summary:"仅该事项，可能标为已读", ...overrides};
  return {...active, messages:[{...active.messages[1], items:[item]}],
    context:{viewProtocol:2, window:0, taskRevision:1, viewId:"oa-view", seen:[[1,"v1"]],
      items:[[1,item.actionId,0,item.revision,item.proof]]}};
}
function scopedResponse(f) {
  f.respond = body => {
    if (body.action === "present")
      return {recorded:true, rendered:{...body.context, viewId:"signed", page:body.render.page, sequence:body.render.sequence}};
    if (body.action === "decideAction") return {state:"completed"};
    return {};
  };
}
for (const opt of ["declined","unchecked","checked","not-offered"]) test("OA confirmation scopes " + opt, async () => {
  const f = await fixture(scopedOARead({oaRead:true, canNotifyOrigin:opt !== "not-offered",
    readProgress:{completed:0, total:2, pending:2}}));
  scopedResponse(f);
  f.ui.render();
  assert.match(f.$("#chat-messages").textContent, /本次问题已取得 0\/2 项/);
  const check = descendants(f.$("#chat-messages")).find(e=>e.tag==="input" && e.type==="checkbox");
  assert.equal(!!check, opt!=="not-offered");
  if (check) {
    assert.equal(check.checked, false);
    check.checked = opt === "checked" || opt === "declined";
  }
  await taskButton(f, opt==="declined" ? "拒绝" : "确认读取此项").events.click();
  const writes=f.posts.filter(p=>p.action==="decideAction");
  assert.equal(writes.length,1);
  assert.equal(writes[0].notifyOrigin,opt==="checked" ? true : undefined);
  assert.equal(writes[0].resumeAnswer,opt==="declined" ? undefined : true);
  assert.equal(f.sends.length,0);
});
for (const mode of ["resume","draft","old"]) test("OA page reopened with a delivered read " + mode, async () => {
  const f = await fixture(scopedOARead({state:"completed", canSummarize:true, revision:3, resumeAnswer:mode!=="old"}));
  scopedResponse(f);
  if (mode==="draft") f.input.value = "先不要动我的输入";
  f.ui.render();
  f.ui.render();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.posts.filter(p=>p.action==="decideAction").length,0);
  assert.equal(f.sends.length,mode==="resume" ? 1 : 0);
  if (mode==="resume") assert.deepEqual(f.sends[0][8].confirmedItem, ["oa-reader",3]);
  if (mode==="draft") assert.equal(f.input.value, "先不要动我的输入");
});

test("database evidence links use the authenticated original and disappear on revocation", async () => {
  const item = {source:"work_log", sourceRevision:3, log:"42", revision:"a".repeat(64), comment:"201",
    commentRevision:"b".repeat(64), label:"<img> 日志"};
  const messages = active.messages.map(m => ({...m, databaseOriginals:[item, {...item, source:"../other"}]}));
  const f = await fixture({...active, messages});
  f.ui.render();
  const links = () => descendants(f.$("#chat-messages")).filter(el => el.tag === "a" && el.href?.startsWith("/database/"));
  assert.equal(links().length, 1);
  const [link] = links();
  assert.equal(link.href, `/database/logs/work_log/42?revision=${item.revision}&source_revision=3&comment_revision=${item.commentRevision}#comment-201`);
  assert.equal(link.rel, "noopener noreferrer");
  assert.equal(link.textContent, "work_log · <img> 日志 · 评论 201");
  f.data = {...active, revision:8};
  await f.ui.refresh();
  assert.equal(links().length, 0);
});

test("database viewer pins the source and scrolls only to an unchanged comment", async () => {
  const {runInNewContext} = await import("node:vm");
  const source = readFileSync(new URL("../agentbridge/workspace/static/original.js", import.meta.url), "utf8");
  for (const changed of [false, true]) {
    const document = createDocument(), elements = new Map(), scrolls = [];
    const create = document.createElement;
    document.createElement = tag => {
      const el = create(tag), append = el.append.bind(el);
      el.scrollIntoView = () => scrolls.push(el.id);
      el.append = (...nodes) => append(...nodes.map(n => typeof n === "string" ? create("text") : n));
      return el;
    };
    const get = document.querySelector = selector => {
      if (!elements.has(selector)) elements.set(selector, document.createElement("div"));
      return elements.get(selector);
    };
    document.getElementById = id => descendants(get("#comments")).find(el => el.id === id);
    const location = new URL("https://local.invalid/database/logs/work_log/42?revision=log&source_revision=3&comment_revision=expected#comment-201");
    const fetch = async (path, opts) => {
      assert.equal(path, "/api/database/logs/work_log/42?comment_anchor=201&source_revision=3");
      assert.equal(opts.cache, "no-store");
      return {ok:true, status:200, json:async () => ({
        revision:"log", paragraphs:[], comment_offset:200, comments_visible:true,
        comments:[{id:"201", revision:changed ? "new" : "expected", text:"末条评论"}]
      })};
    };
    await runInNewContext(source, {document, location, URL, URLSearchParams, fetch});
    assert.equal(get("#record").hidden, false);
    assert.equal(get("#changed").hidden, !changed);
    assert.deepEqual(scrolls, changed ? [] : ["comment-201"]);
    const previous = descendants(get("#comments")).find(el => el.tag === "a");
    assert.equal(new URL(previous.href).searchParams.get("source_revision"), "3");
    assert.equal(new URL(previous.href).searchParams.get("comment_offset"), "0");
  }
});

test("hidden pages release read streams and resume at their own cursor without cancelling a turn", async t => {
  const original = globalThis.EventSource, live = new Set();
  t.after(() => { globalThis.EventSource = original; });
  globalThis.EventSource = class {
    constructor(url) { this.url = url; live.add(this); }
    close() { live.delete(this); }
    addEventListener(name, listener) { this[name] = listener; }
  };
  const tabs = Array.from({length:8}, (_, i) => {
    const document = {visibilityState: i ? "hidden" : "visible"};
    const state = {
      account: {}, conversation:{capabilities:{unified:i % 2 === 0}, revision:3, activity:"prior"},
      timelineCursor:17, timelineReconnectFailures:0, webPage:"page" + i, taskCards:new Map(),
      activeStreams:new Map([["job", {}]]), hasTurnDraft:true,
    };
    const lifecycle = createLifecycle(), scope = lifecycle.scope(), requests = [];
    t.after(() => lifecycle.dispose());
    const observers = createObservers({
      document, state, lifecycle, getScope:() => scope, inbox:{refresh() {}},
      $:() => ({querySelector:() => ({}), setAttribute() {}}),
      scopedApi:() => async url => { requests.push(url); return {}; },
      conversations:{refresh() { requests.push("refresh"); }, handleHeadEvent() { requests.push("head"); }},
    });
    observers.openTimelineStream();
    observers.startWorkspaceObservers();
    return {observers, state, document, requests};
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(live.size, 1);
  assert.ok(tabs.slice(1).every(tab => !tab.requests.length));
  for (const {state, document, observers, requests} of tabs) {
    document.visibilityState = "visible";
    observers.refreshWorkspaceState();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(live.size, 1);
    const source = [...live][0];
    assert.ok(requests.includes(state.eventSource ? "/api/timeline?after=17&limit=200" : "refresh"));
    source.onerror();
    document.visibilityState = "hidden";
    observers.scheduleWorkspaceRefresh();
    assert.equal(state.timelineReconnectTimer, null);
    assert.equal(state.conversationReconnectTimer, null);
    assert.equal(state.gatewayStatusTimer, null);
    state.timelineCursor = 23;
    state.conversation.revision = 6;
    document.visibilityState = "visible";
    observers.refreshWorkspaceState();
    assert.equal(live.size, 1);
    const resumed = [...live][0];
    assert.match(resumed.url, state.eventSource ? /after=23/ : /knownRevision=6&knownActivity=prior&webPage=page/);
    document.visibilityState = "hidden";
    observers.scheduleWorkspaceRefresh();
    resumed.onopen();
    resumed.head?.({data:"{}"});
    resumed.cursor?.({lastEventId:100});
    resumed.reconnect();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(live.size, 0);
    assert.equal(requests.includes("head"), false);
    assert.equal(state.timelineCursor, 23);
    assert.equal(state.conversationStreamOpen, false);
    assert.equal(state.gatewayStatusTimer, null);
    assert.equal(state.activeStreams.size, 1);
    assert.ok(state.hasTurnDraft);
  }
});

test("failed page registration never poisons a manual refresh with an unknown page", async () => {
  const f = await fixture({...active, capabilities:{unified:true}});
  f.data = {...f.data, capabilities:{unified:true, pages:true}};
  f.postError = new Error("registration interrupted");
  f.input.value = "本人未发草稿";
  await f.ui.load(f.scope);
  assert.equal(f.state.conversationBlocked, true);
  assert.ok(!f.state.webPage);
  assert.equal(f.posts.at(-1).action, "page");
  const failedPage = f.posts.at(-1).webPage;
  assert.ok(failedPage);
  f.postError = null;
  await f.ui.load(f.scope);
  assert.equal(f.state.conversationBlocked, false);
  assert.equal(f.state.webPage, f.posts.at(-1).webPage);
  assert.notEqual(f.state.webPage, failedPage);
  assert.equal(f.input.value, "本人未发草稿");
  assert.deepEqual(f.posts.map(p => p.action), ["page", "page"]);
});

test("visible tabs bound idle streams across both protocols and relinquish slots on pause", async t => {
  const original = globalThis.EventSource, live = new Set(), held = new Set();
  t.after(() => { globalThis.EventSource = original; });
  globalThis.EventSource = class {
    constructor(url) { this.url = url; live.add(this); }
    close() { live.delete(this); }
    addEventListener(name, listener) { this[name] = listener; }
  };
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const locks = {
    async request(name, options, run) {
      await tick();
      if (held.has(name)) return run(null);
      held.add(name);
      try { return await run({name}); } finally { held.delete(name); }
    },
  };
  const tabs = Array.from({length:8}, (_, i) => {
    const document = {visibilityState:"visible", defaultView:{navigator:{locks}}};
    const state = {
      account:{}, conversation:{capabilities:{unified:i % 2 === 0}, revision:3},
      webPage:"page" + i, activeStreams:new Map([["job", {}]]), hasTurnDraft:true, taskCards:new Map(),
      timelineReconnectFailures:0, timelineCursor:17,
    };
    const lifecycle = createLifecycle(), scope = lifecycle.scope(), requests = [];
    t.after(() => lifecycle.dispose());
    const observers = createObservers({
      document, state, lifecycle, getScope:() => scope, inbox:{refresh() {}},
      $:() => ({querySelector:() => ({}), setAttribute() {}}),
      scopedApi:() => async url => { requests.push(url); return {}; },
      conversations:{refresh() { requests.push("refresh"); }},
    });
    observers.openTimelineStream();
    observers.startWorkspaceObservers();
    return {observers, state, document, scope, requests};
  });
  const settle = async () => { await tick(); await tick(); await tick(); };
  await settle();
  assert.equal(live.size, 2);
  assert.equal(held.size, 2);
  assert.ok(tabs[0].state.conversationEventSource && tabs[1].state.eventSource);
  assert.ok(tabs.every(tab => tab.requests.includes("/api/gateway")));
  const paused = tabs[0];
  paused.document.visibilityState = "hidden";
  paused.observers.scheduleWorkspaceRefresh();
  tabs[1].scope.dispose();
  await settle();
  assert.equal(held.size, 0);
  assert.equal(live.size, 0);
  tabs[2].observers.refreshWorkspaceState();
  tabs[2].observers.stopWorkspaceObservers();
  tabs[3].observers.refreshWorkspaceState();
  tabs[4].observers.refreshWorkspaceState();
  await settle();
  assert.ok(!tabs[2].state.conversationEventSource);
  assert.ok(tabs[3].state.eventSource && tabs[4].state.conversationEventSource);
  tabs[3].state.eventSource.onerror();
  tabs[4].state.conversationEventSource.reconnect();
  tabs[3].observers.stopWorkspaceObservers();
  tabs[4].observers.stopWorkspaceObservers();
  await settle();
  assert.equal(held.size, 0);
  assert.equal(live.size, 0);
  assert.ok(tabs.every(tab => tab.state.activeStreams.size && tab.state.hasTurnDraft));
});

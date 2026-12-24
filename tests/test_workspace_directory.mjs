import test from "node:test";
import assert from "node:assert/strict";
import {blankView,draftKey,syncTarget,rowSyncTag,syncUpdate,scopeSelection} from "../agentbridge/workspace/static/workspace_directory.mjs";
import {conversationSelection} from "../agentbridge/workspace/static/workspace_conversations.mjs";
import {createWorkspaceRequests} from "../agentbridge/workspace/static/workspace_request.mjs";
import {createLifecycle} from "../agentbridge/workspace/static/workspace_lifecycle.mjs";

test("blank drafts do not carry original messages or signed context into their first send",()=>{
  const view={activeId:"a",revision:8,conversations:[{id:"a",epoch:1}],endpoints:[{id:"web",channel:"web"}],
    messages:[{text:"old"}],context:{seen:[[1,"version"]]}};
  const draft=blankView(view,{title:"会议"});
  assert.equal(draft.messages.length,0);
  assert.deepEqual(conversationSelection(draft),{conversation:{create:{title:"会议"},revision:8}});
  assert.notEqual(draftKey(draft),draftKey(view));
  assert.notEqual(draftKey(view),draftKey({...view,conversations:[{id:"a",epoch:2}]}));
  assert.equal(view.messages[0].text,"old");
});
test("negotiated page selection is confined to the conversation endpoint and its own dispatch",async()=>{
  const scope=createLifecycle().scope();
  const calls=[];
  const requests=createWorkspaceRequests({document:{cookie:""},getScope:()=>scope,getPage:()=>"page",
    fetch:async(path,opts)=>{calls.push(opts.body?JSON.parse(opts.body):null);return {ok:true,json:async()=>({})};}});
  await requests.api("/api/conversations");
  await requests.api("/api/conversations",{method:"POST",body:{action:"history"}});
  await requests.api("/api/tasks");
  await requests.fetchChatStreamResponse({message:"x",idempotencyKey:"request",attachments:[],
    hostSelection:{conversation:{id:"a"}},activeStream:{controller:new AbortController()}});
  assert.deepEqual(calls.slice(0,3),[{action:"read",webPage:"page"},{action:"history",webPage:"page"},null]);
  assert.deepEqual(calls[3].conversation,{id:"a",webPage:"page"});
  scope.dispose();
});

test("the current host reports only its own paired destination, with pause taking precedence",()=>{
  const web={id:"w",channel:"web",instanceId:"pi"};
  const tg={channel:"telegram",id:"p",instanceId:"pi"};
  const conversation={id:"a",epoch:1,available:true,endpointIds:["w","p"]};
  const view={capabilities:{"shared-mirror":1},activeId:"a",endpoints:[web,tg],conversations:[conversation]};
  const item={id:"a",epoch:1,syncRevision:7,sync:"all",modes:{pi:"results",nano:"off"}};
  const target=syncTarget(view,item,"pi");
  assert.equal(target.mode,"results");
  const draft=blankView({...view,activeDirectory:item},{endpointIds:["w","p"],template:"saved",mode:"all"});
  assert.equal(syncTarget(draft,draft.conversations[0],"pi"),undefined);
  assert.equal(draft.activeDirectory,null);
  assert.equal(draft.create.mode,undefined);
  assert.equal(draft.create.template,"saved");
  assert.deepEqual(syncUpdate(item,target,"off"),{
    action:"sync",id:"a",epoch:1,syncRevision:7,mode:"all",modes:{pi:"off",nano:"off"}});
  assert.equal(item.modes.pi,"results");
  assert.equal(syncTarget(view,item,"nano"),undefined);
  tg.paused=true;
  assert.equal(syncTarget(view,item,"pi").paused,true);
  assert.equal(syncTarget({...view,activeId:"b"},item,"pi"),undefined);
  assert.equal(syncTarget({...view,endpoints:[web]},item,"pi"),undefined);
  assert.equal(syncTarget({...view,capabilities:{}},item,"pi"),undefined);
  assert.equal(syncTarget(view,{...item,epoch:2},"pi"),undefined);
  conversation.endpointIds=["w"];
  assert.equal(syncTarget(view,item,"pi"),undefined);
});

test("web-only scope never enables delivery, and the default follows the selected web host",()=>{
  const view={endpoints:[{id:"w",channel:"web"},{id:"x",channel:"web"}],capabilities:{"shared-mirror":1}};
  assert.deepEqual(scopeSelection(view,["w"],"all","w"),{action:"resetTemplate"});
  assert.equal(scopeSelection(view,["x"],"off","w"),undefined);
  assert.equal(scopeSelection(view,["w","p"],"all","w"),undefined);
  const ids=["w","x"];
  assert.deepEqual(scopeSelection(view,ids,"results","w"),{action:"template",endpointIds:ids,mode:"off"});
  view.endpoints.push({id:"p",channel:"telegram"});
  assert.equal(scopeSelection(view,["w","p"],"results","w").mode,"results");
  view.capabilities={};
  assert.equal(scopeSelection(view,["w","p"],"all","w").mode,"off");
});

test("directory navigate guards unsaved views via switchView, toggles batch manage mode, and closes mobile drawer", async () => {
  const {createDirectory} = await import("../agentbridge/workspace/static/workspace_directory.mjs");
  const {createDocument} = await import("./workspace_dom_fixture.mjs");
  const document = createDocument(), elements = new Map();
  const $ = sel => {
    if (!elements.has(sel)) elements.set(sel, document.createElement("div"));
    return elements.get(sel);
  };
  const rail = $("#thread-directory");
  rail.querySelector = () => null;
  $("#thread-rename").querySelector = () => document.createElement("span");
  const input = document.createElement("textarea");
  input.focus = () => { input.focused = true; };
  $("#chat-form").elements = {message: input};
  const scope = createLifecycle().scope();
  const state = {
    account: {accountId:"a1"},
    activeStreams: new Map(),
    composerAttachments: [],
    hostChoices: {default_instance_id:"pi1"},
    conversation: {
      activeId:"c1", revision:3, epoch:1, access:"active",
      capabilities:{directory:1, unified:1},
      endpoints:[{id:"w1", channel:"web", instanceId:"pi1"}],
      conversations:[{id:"c1", epoch:1, title:"主会话", available:true, endpointIds:["w1"]}],
      messages:[],
    },
  };
  let allowSwitch = false, switched = 0, selected = 0;
  const dir = createDirectory({
    document, $, state, getScope: () => scope,
    turn: {hasDraft:() => false, saveDraft:() => null, restoreDraft() {}, locate:async () => {}},
    toast() {}, reload: async () => {}, restoreComposer() {}, sync() {}, change: async () => {}, refresh: async () => {},
    confirm: () => true,
    switchView: async view => { assert.equal(view, "chat"); switched++; return allowSwitch; },
    api: async () => ({items:[{id:"c1", epoch:1, title:"主会话", activity:1700000000, pinned:false, archived:false}], more:false}),
    request: async () => { selected++; return state.conversation; },
  });
  const origAdd = globalThis.addEventListener;
  globalThis.addEventListener = () => {};
  try { dir.bind(); } finally { globalThis.addEventListener = origAdd; }
  await dir.read();
  // Mobile drawer open / close toggles attributes cleanly.
  $("#thread-drawer-open").onclick();
  assert.equal(rail.dataset.drawerOpen, "true");
  assert.equal($("#thread-drawer-backdrop").hidden, false);
  // Clicking thread while switchView refuses (e.g., unsaved skill draft) does not switch or focus.
  await dir.navigate({id:"c1", epoch:1});
  assert.equal(switched, 1);
  assert.equal(selected, 0);
  assert.notEqual(input.focused, true);
  // Once allowed, clicking the already-active conversation switches back to chat, closes drawer, and focuses composer.
  allowSwitch = true;
  await dir.navigate({id:"c1", epoch:1});
  assert.equal(switched, 2);
  assert.equal(rail.dataset.drawerOpen, "false");
  assert.equal(input.focused, true);
  // Manage button toggles data-managing cleanly.
  $("#thread-manage").onclick();
  assert.equal(rail.dataset.managing, "true");
  assert.equal($("#thread-manage").textContent, "完成");
  assert.equal($("#thread-batch-bar").hidden, false);
  // Select-all toggles all visible rows on the page.
  $("#thread-select-all").onclick();
  assert.equal($("#thread-select-all").textContent, "取消全选");
  assert.equal($("#thread-batch").textContent, "归档所选 (1)");
  $("#thread-select-all").onclick();
  assert.equal($("#thread-select-all").textContent, "全选本页");
  assert.equal($("#thread-batch").hidden, true);
  $("#thread-manage").onclick();
  assert.equal(rail.dataset.managing, "false");
  assert.equal($("#thread-batch-bar").hidden, true);
  // Escape clears non-empty search query and reloads directory.
  $("#thread-query").value = "关键词";
  $("#thread-query").onkeydown({key:"Escape", isComposing:false, preventDefault() {}});
  assert.equal($("#thread-query").value, "");
  // Saving empty draft deletes any previously parked ghost draft.
  input.value = "临时草稿";
  dir.saveDraft(state.conversation);
  input.value = "";
  dir.saveDraft(state.conversation);
  dir.restoreDraft();
  assert.equal(input.value, "");
  // rowSyncTag surfaces active/paused TG sync badges for unarchived items only.
  const viewWithTg = {
    capabilities:{"shared-mirror":1},
    endpoints:[{id:"w1",channel:"web",instanceId:"pi1"},{id:"t1",channel:"telegram",instanceId:"pi1",paused:false}],
    conversations:[{id:"c1",epoch:1,available:true,endpointIds:["w1","t1"]}],
  };
  assert.deepEqual(rowSyncTag(viewWithTg, {id:"c1",epoch:1,archived:false,sync:"results",modes:{}}, "pi1"),
    {label:"TG", paused:false, mode:"results"});
  assert.equal(rowSyncTag(viewWithTg, {id:"c1",epoch:1,archived:false,sync:"off",modes:{}}, "pi1"), null);
  viewWithTg.endpoints[1].paused = true;
  assert.deepEqual(rowSyncTag(viewWithTg, {id:"c1",epoch:1,archived:false,sync:"all",modes:{}}, "pi1"),
    {label:"TG 暂停", paused:true, mode:"all"});
  assert.equal(rowSyncTag(viewWithTg, {id:"c1",epoch:1,archived:true,sync:"all",modes:{}}, "pi1"), null);
  scope.dispose();
});

test("rename surfaces specific INVALID_REQUEST reasons and refreshes inline titleRevision on conflict", async () => {
  const {createDirectory} = await import("../agentbridge/workspace/static/workspace_directory.mjs");
  const {createDocument} = await import("./workspace_dom_fixture.mjs");
  const document = createDocument(), elements = new Map();
  const $ = sel => {
    if (!elements.has(sel)) elements.set(sel, document.createElement("div"));
    return elements.get(sel);
  };
  const rail = $("#thread-directory");
  rail.querySelector = () => null;
  const renameSpan = document.createElement("span");
  $("#thread-rename").querySelector = () => renameSpan;
  const inlineName = $("#thread-inline-name");
  inlineName.select = () => {};
  const menu = $("#thread-edit");
  menu.open = false;
  menu.showModal = () => { menu.open = true; };
  menu.close = () => { menu.open = false; };
  menu.addEventListener = () => {};
  $("#chat-form").elements = {message: document.createElement("textarea")};
  const scope = createLifecycle().scope();
  const toasts = [];
  const state = {
    account: {accountId:"a1"},
    activeStreams: new Map(),
    composerAttachments: [],
    hostChoices: {default_instance_id:"pi1"},
    conversation: {
      activeId:"c1", revision:3, epoch:1, access:"active",
      capabilities:{directory:1, unified:1},
      endpoints:[{id:"w1", channel:"web", instanceId:"pi1"}],
      conversations:[{id:"c1", epoch:1, title:"OA 待办", available:true, endpointIds:["w1"]}],
      activeDirectory:{id:"c1", epoch:1, title:"OA 待办", titleRevision:0, revision:0, pinned:false, archived:false, sync:"off", modes:{}, syncRevision:0},
      messages:[],
    },
  };
  const renameCalls = [];
  let mode = "invalid", serverTitle = "OA 待办", serverTitleRev = 0;
  const dir = createDirectory({
    document, $, state, getScope: () => scope,
    turn: {hasDraft:() => false, saveDraft:() => null, restoreDraft() {}, locate:async () => {}},
    toast(msg, err) { toasts.push({msg, err}); },
    reload: async () => {}, restoreComposer() {}, sync() { dir.update(); }, change: async () => {},
    confirm: () => true,
    refresh: async () => {
      state.conversation.activeDirectory = {...state.conversation.activeDirectory, title:serverTitle, titleRevision:serverTitleRev};
      state.conversation.conversations[0].title = serverTitle;
      dir.update();
      return true;
    },
    api: async (_path, opts) => {
      const body = opts?.body || {};
      if (body.action === "directory") {
        return {items:[{...state.conversation.activeDirectory, title:serverTitle, titleRevision:serverTitleRev, activity:1700000000}], more:false};
      }
      if (body.action === "rename") {
        renameCalls.push(body);
        if (mode === "invalid") {
          throw Object.assign(new Error("会话名称不能为纯 8 位数字（避免与确认码混淆）"), {code:"INVALID_REQUEST"});
        }
        if (mode === "internal") {
          throw Object.assign(new Error("WORKSPACE_INTERNAL_ERROR"), {code:"WORKSPACE_INTERNAL_ERROR"});
        }
        if (mode === "conflict" && body.titleRevision === 0) {
          serverTitle = "远端改名";
          serverTitleRev = 1;
          throw Object.assign(new Error("CONVERSATION_CHANGED"), {code:"CONVERSATION_CHANGED"});
        }
        serverTitle = body.title;
        serverTitleRev = body.titleRevision + 1;
        state.conversation.activeDirectory = {...state.conversation.activeDirectory, title:serverTitle, titleRevision:serverTitleRev};
        state.conversation.conversations[0].title = serverTitle;
        return {saved:true};
      }
      return {};
    },
    request: async () => state.conversation,
  });
  const origAdd = globalThis.addEventListener;
  globalThis.addEventListener = () => {};
  try { dir.bind(); } finally { globalThis.addEventListener = origAdd; }
  dir.update();
  await dir.read();

  // 1. Inline rename surfaces specific INVALID_REQUEST message and keeps input open.
  $("#thread-rename").onclick();
  inlineName.value = "20261223";
  $("#thread-inline").onsubmit({preventDefault() {}});
  await new Promise(r => setTimeout(r, 10));
  assert.equal(toasts.at(-1).msg, "会话名称不能为纯 8 位数字（避免与确认码混淆）");
  assert.equal($("#thread-inline").hidden, false);

  // 2. Internal errors do not leak raw codes.
  mode = "internal";
  inlineName.value = "OA待办20261223";
  $("#thread-inline").onsubmit({preventDefault() {}});
  await new Promise(r => setTimeout(r, 10));
  assert.equal(toasts.at(-1).msg, "未保存。请检查名称或重新打开以核对最新版本。");

  // 3. Inline rename conflict updates renaming.titleRevision so a second save succeeds.
  mode = "conflict";
  inlineName.value = "OA待办20261223";
  $("#thread-inline").onsubmit({preventDefault() {}});
  await new Promise(r => setTimeout(r, 10));
  assert.equal(toasts.at(-1).msg, "现名为「远端改名」。保留现名请取消，确认覆盖请再次保存。");
  assert.equal($("#thread-inline").hidden, false);
  $("#thread-inline").onsubmit({preventDefault() {}});
  await new Promise(r => setTimeout(r, 10));
  assert.equal(renameCalls.at(-1).titleRevision, 1);
  assert.equal($("#thread-inline").hidden, true);
  assert.equal(state.conversation.activeDirectory.title, "OA待办20261223");

  // 4. Modal rename surfaces specific INVALID_REQUEST reason in #thread-error without hiding dialog.
  mode = "invalid";
  const moreBtn = $("#thread-list").children[0].children[2];
  moreBtn.events.click();
  $("#thread-name").value = "20261223";
  $("#thread-form").onsubmit({preventDefault() {}});
  await new Promise(r => setTimeout(r, 10));
  assert.equal(menu.open, true);
  assert.equal($("#thread-error").textContent, "会话名称不能为纯 8 位数字（避免与确认码混淆）");
  scope.dispose();
});

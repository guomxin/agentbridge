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
  let allowSwitch = false, switched = 0, selected = 0, reads = 0;
  const firstPage = {items:[{id:"c1", epoch:1, title:"主会话", activity:1700000000, pinned:false, archived:false}], more:false};
  const dir = createDirectory({
    document, $, state, getScope: () => scope,
    turn: {hasDraft:() => false, saveDraft:() => null, restoreDraft() {}, locate:async () => {}},
    toast() {}, reload: async () => {}, restoreComposer() {}, sync() {}, change: async () => {}, refresh: async () => {},
    confirm: () => true,
    switchView: async view => { assert.equal(view, "chat"); switched++; return allowSwitch; },
    api: async () => { reads++; return firstPage; },
    request: async () => { selected++; return state.conversation; },
  });
  const origAdd = globalThis.addEventListener;
  globalThis.addEventListener = () => {};
  try { dir.bind(); } finally { globalThis.addEventListener = origAdd; }
  // Archiving another thread changes the recent page but not the active
  // selection, last message, or visible titles in the complete thread list.
  state.conversation.conversations.push({...state.conversation.conversations[0],id:"c2",title:"次会话"});
  state.conversation.recentDirectory = {...firstPage, items:[
    ...firstPage.items, {...firstPage.items[0],id:"c2",title:"次会话"}]};
  dir.update();
  assert.equal($("#thread-list").children.length, 2);
  state.conversation = {...state.conversation, revision:4, recentDirectory:firstPage};
  dir.update({force:true});
  assert.equal(reads, 0);
  assert.equal($("#thread-list").children.length, 1);
  dir.update({force:true});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads, 1);
  dir.update();
  assert.equal(reads, 1);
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

test("search snippets highlight safely, includeArchived opt-in works, and archived hits open manage modal", async () => {
  const {createDirectory, highlightSnippetParts} = await import("../agentbridge/workspace/static/workspace_directory.mjs");
  const {createDocument, descendants} = await import("./workspace_dom_fixture.mjs");
  // Pure safe split handles case-insensitive match without HTML injection.
  assert.deepEqual(highlightSnippetParts("关于 <script>Alpha</script> 的记录", "alpha"), [
    {text: "关于 <script>", mark: false},
    {text: "Alpha", mark: true},
    {text: "</script> 的记录", mark: false},
  ]);

  const document = createDocument(), elements = new Map();
  const $ = sel => {
    if (!elements.has(sel)) elements.set(sel, document.createElement("div"));
    return elements.get(sel);
  };
  const rail = $("#thread-directory");
  rail.querySelector = () => null;
  $("#thread-rename").querySelector = () => document.createElement("span");
  const menu = $("#thread-edit");
  menu.open = false;
  menu.showModal = () => { menu.open = true; };
  menu.close = () => { menu.open = false; };
  menu.addEventListener = () => {};
  $("#chat-form").elements = {message: document.createElement("textarea")};
  const scope = createLifecycle().scope();
  const calls = [], toasts = [];
  let selected = 0;
  const state = {
    account: {accountId: "a1"},
    activeStreams: new Map(),
    composerAttachments: [],
    hostChoices: {default_instance_id: "pi1"},
    conversation: {
      activeId: "c1", revision: 3, epoch: 1, access: "active",
      capabilities: {directory: 1, unified: 1},
      endpoints: [{id: "w1", channel: "web", instanceId: "pi1"}],
      conversations: [{id: "c1", epoch: 1, title: "主会话", available: true, endpointIds: ["w1"]}],
      messages: [],
    },
  };
  const dir = createDirectory({
    document, $, state, getScope: () => scope,
    turn: {hasDraft: () => false, saveDraft: () => null, restoreDraft() {}, locate: async () => {}},
    toast: msg => toasts.push(msg),
    reload: async () => {}, restoreComposer() {}, sync() {}, change: async () => {}, refresh: async () => {},
    confirm: () => true,
    request: async () => { selected++; return state.conversation; },
    api: async (_path, opts) => {
      calls.push(opts.body);
      const items = [{
        id: "c1", epoch: 1, title: "主会话", activity: 1700000000, pinned: false, archived: false,
        ticket: 2, matchCount: 3, matchRole: "assistant", matchSnippet: "…关于星辰计划的进展总结…",
      }];
      if (opts.body.includeArchived) {
        items.push({
          id: "c-arch", epoch: 1, title: "旧归档", activity: 1690000000, pinned: false, archived: true,
          ticket: 1, matchCount: 1, matchRole: "user", matchSnippet: "归档里的星辰计划记录",
        });
      }
      return {items, more: false};
    },
  });
  const origAdd = globalThis.addEventListener;
  globalThis.addEventListener = () => {};
  try { dir.bind(); } finally { globalThis.addEventListener = origAdd; }

  // Empty query hides the includeArchived toggle.
  $("#thread-query").value = "";
  await dir.read();
  assert.equal($("#thread-search-scope").hidden, true);
  assert.equal(calls.at(-1).includeArchived, undefined);

  // Non-empty query reveals toggle, renders <mark> snippet and matchCount.
  $("#thread-query").value = "星辰计划";
  await dir.read();
  assert.equal($("#thread-search-scope").hidden, false);
  const marks = descendants($("#thread-list")).filter(n => n.tag === "mark");
  assert.equal(marks.length, 1);
  assert.equal(marks[0].textContent, "星辰计划");
  assert.match($("#thread-list").textContent, /3 处匹配/);
  assert.match($("#thread-list").textContent, /助手：/);

  // Checking includeArchived passes flag, renders archived tag, and clicking opens edit modal instead of select.
  $("#thread-search-archived").checked = true;
  $("#thread-search-archived").onchange();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(calls.at(-1).includeArchived, true);
  assert.equal($("#thread-label").textContent, "全部匹配");
  assert.match($("#thread-list").textContent, /已归档/);
  const archivedRowOpen = $("#thread-list").children[1].children[1];
  await archivedRowOpen.events.click();
  assert.equal(selected, 0);
  assert.equal(menu.open, true);
  assert.match(toasts.at(-1), /已归档/);
  scope.dispose();
});

async function withDraftDirectory(check, overrides = {}) {
  const {createDirectory} = await import("../agentbridge/workspace/static/workspace_directory.mjs");
  const {createDocument} = await import("./workspace_dom_fixture.mjs");
  const backing = new Map();
  const fakeStorage = new Proxy({}, {
    get(_t, prop) {
      if (prop === "getItem") return k => (backing.has(k) ? backing.get(k) : null);
      if (prop === "setItem") return (k, v) => { backing.set(k, String(v)); };
      if (prop === "removeItem") return k => { backing.delete(k); };
      return backing.get(prop);
    },
    ownKeys() { return [...backing.keys()]; },
    getOwnPropertyDescriptor(_t, prop) {
      return backing.has(prop) ? {enumerable: true, configurable: true, value: backing.get(prop)} : undefined;
    },
  });
  const origStorage = globalThis.sessionStorage;
  Object.defineProperty(globalThis, "sessionStorage", {value: fakeStorage, configurable: true, writable: true});
  try {
    const document = createDocument(), elements = new Map();
    const $ = sel => {
      if (!elements.has(sel)) elements.set(sel, document.createElement("div"));
      return elements.get(sel);
    };
    const rail = $("#thread-directory");
    rail.querySelector = () => null;
    $("#thread-rename").querySelector = () => document.createElement("span");
    $("#composer-context").hidden = true;
    const input = document.createElement("textarea");
    input.value = "";
    input.focus = () => {};
    $("#chat-form").elements = {message: input};
    const scope = createLifecycle().scope();
    const state = {
      account: {accountId: "acc-draft"},
      activeStreams: new Map(),
      composerAttachments: [],
      composerSkillTrial: null,
      hostChoices: {default_instance_id: "pi1"},
      conversation: {
        activeId: "c1", revision: 2, epoch: 1, access: "active",
        capabilities: {directory: 1, unified: 1},
        endpoints: [{id: "w1", channel: "web", instanceId: "pi1"}],
        conversations: [
          {id: "c1", epoch: 1, title: "当前会话", available: true, endpointIds: ["w1"]},
          {id: "c2", epoch: 2, title: "另一个会话", available: true, endpointIds: ["w1"]},
        ],
        messages: [],
      },
    };
    const calls = [], contexts = [];
    const dir = createDirectory({
      document, $, state, getScope: () => scope,
      turn: {hasDraft: () => Boolean(input.value), saveDraft: () => ({source:state.conversation.activeId}),
        restoreDraft(context) { contexts.push(context); }, locate: async () => {}},
      toast() {}, reload: async () => {}, restoreComposer() {}, sync() {}, change: async () => {}, refresh: async () => {},
      confirm: () => true,
      api: async () => ({items: [
        {id: "c1", epoch: 1, title: "当前会话", activity: 1700000001, pinned: false, archived: false},
        {id: "c2", epoch: 2, title: "另一个会话", activity: 1700000000, pinned: false, archived: false},
      ], more: false}),
      request: async (_scope, body) => {
        calls.push(body);
        const view = state.conversation;
        const row = {id:"c3", epoch:1, title:"新对话", available:true, endpointIds:["w1"]};
        return {...view, activeId:row.id, conversations:[row,...view.conversations], revision:view.revision+1};
      },
      applySelection(result) {
        dir.saveDraft(state.conversation);
        input.value = "";
        state.composerAttachments = [];
        state.conversation = result;
        dir.update();
        dir.restoreDraft();
        return true;
      },
      ...overrides,
    });
    const origAdd = globalThis.addEventListener;
    globalThis.addEventListener = () => {};
    try { dir.bind(); } finally { globalThis.addEventListener = origAdd; }

    try { await check({dir, state, $, backing, input, calls, contexts}); }
    finally { scope.dispose(); }
  } finally {
    Object.defineProperty(globalThis, "sessionStorage", {value: origStorage, configurable: true, writable: true});
  }
}

test("parked drafts mirror plain text to sessionStorage, support jump/discard, prune stale epochs, and show restore banner", () =>
  withDraftDirectory(({dir, state, $, backing, input}) => {
    // Seed a valid parked draft on c2/2 and a stale-epoch draft on c2/1.
    backing.set("agentbridge:draft:acc-draft:c2/2", "明天记得提交季度计划");
    backing.set("agentbridge:draft:acc-draft:c2/1", "旧代次残留草稿");
    dir.update();
    // Stale epoch draft is automatically pruned!
    assert.equal(backing.has("agentbridge:draft:acc-draft:c2/1"), false);
    assert.equal(backing.has("agentbridge:draft:acc-draft:c2/2"), true);
    // Sidebar parked drafts bar shows count 1 and expands with jump + discard controls.
    assert.equal($("#thread-drafts-bar").hidden, false);
    assert.equal($("#thread-drafts-toggle").textContent, "暂存草稿 (1)");
    $("#thread-drafts-toggle").onclick();
    assert.equal($("#thread-drafts-list").hidden, false);
    assert.match($("#thread-drafts-list").textContent, /另一个会话.*明天记得提交季度计划/);

    // Flush active input mirrors plain text, but skips when attachments exist.
    input.value = "活跃会话里的草稿";
    dir.flushDraft();
    assert.equal(backing.get("agentbridge:draft:acc-draft:c1/1"), "活跃会话里的草稿");
    state.composerAttachments = [{id: "att1"}];
    dir.flushDraft();
    assert.equal(backing.has("agentbridge:draft:acc-draft:c1/1"), false);
    state.composerAttachments = [];

    // Discarding c2/2 removes storage and hides drafts bar.
    dir.discardDraft("c2/2");
    assert.equal(backing.has("agentbridge:draft:acc-draft:c2/2"), false);
    assert.equal($("#thread-drafts-bar").hidden, true);

    // Restoring a stored draft onto c1/1 shows the lightweight clearable banner in #composer-context.
    input.value = "";
    backing.set("agentbridge:draft:acc-draft:c1/1", "刷新后恢复的草稿");
    dir.restoreDraft();
    assert.equal(input.value, "刷新后恢复的草稿");
    assert.equal($("#composer-context").hidden, false);
    assert.match($("#composer-context").textContent, /已恢复暂存草稿/);
  }));

test("a blank first message survives selection and only an explicit jump moves its local files into a new thread", () =>
  withDraftDirectory(async ({dir, state, $, backing, input, calls, contexts}) => {
    const current = state.conversation;
    const blank = state.conversation = dir.decorate({...current, activeId:null, access:"empty", conversations:[]});
    dir.update();
    assert.equal(dir.saveDraft(blank), false);
    input.value = "待修改的首条消息";
    dir.flushDraft();
    assert.equal(backing.get("agentbridge:draft:acc-draft:draft/0"), input.value);
    const file = {id:"local", sharedConversation:"draft", content:"private"};
    state.composerAttachments = [file];
    assert.equal(dir.saveDraft(blank), true);
    assert.equal(backing.size, 0);

    // Mimic another device changing the central selection before first send.
    state.conversation = current;
    state.composerAttachments = [];
    input.value = "";
    dir.update();
    dir.restoreDraft();
    assert.equal(dir.hasDraft(blank), true);
    assert.equal(input.value, "");
    assert.deepEqual(state.composerAttachments, []);
    assert.deepEqual(calls, []);
    assert.equal(dir.listParkedDrafts()[0].preview, "待修改的首条消息");
    $("#thread-drafts-toggle").onclick();
    const jump = $("#thread-drafts-list").children[0].children[0];
    assert.match(jump.textContent, /未发送的新对话/);
    input.value = "当前会话的草稿";
    await jump.events.click();
    assert.deepEqual(calls, [{action:"create"}]);
    assert.equal(state.conversation.activeId, "c3");
    assert.equal(input.value, "待修改的首条消息");
    assert.deepEqual(state.composerAttachments, [{...file, sharedConversation:"c3"}]);
    assert.equal(file.sharedConversation, "draft");
    assert.deepEqual(contexts, []);
    assert.equal(dir.hasDraft(blank), false);
    assert.equal(dir.listParkedDrafts()[0].preview, "当前会话的草稿");
    dir.flushDraft();
    assert.deepEqual([...backing], [["agentbridge:draft:acc-draft:c1/1", "当前会话的草稿"]]);
  }));

test("blank drafts stay account-local, keep their text when creation is blocked and clear after first send", () =>
  withDraftDirectory(async ({dir, state, $, backing, input, calls}) => {
    const key = "agentbridge:draft:acc-draft:draft/0";
    backing.set(key, "此前未发送的草稿");
    dir.update();
    $("#thread-drafts-toggle").onclick();
    state.hostChanging = true;
    await $("#thread-drafts-list").children[0].children[0].events.click();
    assert.equal(input.value, "");
    assert.equal(backing.get(key), "此前未发送的草稿");
    assert.deepEqual(calls, []);
    state.hostChanging = false;
    const owner = state.account;
    state.account = {accountId:"other"};
    dir.reset();
    dir.update();
    assert.deepEqual(dir.listParkedDrafts(), []);
    dir.created();
    assert.equal(backing.has(key), true);
    state.account = owner;
    dir.reset();
    dir.update();
    assert.equal(dir.listParkedDrafts().length, 1);
    dir.created();
    assert.equal(backing.has(key), false);
    assert.deepEqual(dir.listParkedDrafts(), []);
  }));

test("a cleared history cannot report or restore a draft from the previous epoch", () =>
  withDraftDirectory(({dir, state, backing, input}) => {
    const before = state.conversation;
    dir.update();
    input.value = "原历史的草稿";
    assert.equal(dir.saveDraft(before), true);
    assert.equal(dir.hasDraft(before), true);
    input.value = "";
    state.conversation = {...before, conversations:before.conversations.map(c => c.id === "c1" ? {...c, epoch:2} : c)};
    assert.equal(dir.hasDraft(before), false);
    dir.restoreDraft();
    dir.update();
    assert.equal(input.value, "");
    assert.deepEqual(dir.listParkedDrafts(), []);
    assert.equal(backing.size, 0);
  }));

test("a persisted first message can be reopened after reload without leaking into an existing thread", () =>
  withDraftDirectory(async ({dir, state, $, backing, input, calls}) => {
    const key = "agentbridge:draft:acc-draft:draft/0";
    backing.set(key, "刷新前的新对话");
    dir.update();
    dir.restoreDraft();
    assert.equal(input.value, "");
    $("#thread-drafts-toggle").onclick();
    await $("#thread-drafts-list").children[0].children[0].events.click();
    assert.deepEqual(calls, [{action:"create"}]);
    assert.equal(state.conversation.activeId, "c3");
    assert.equal(input.value, "刷新前的新对话");
    assert.equal(backing.has(key), false);
    assert.deepEqual(dir.listParkedDrafts(), []);
  }));

test("TG badges follow local and remote changes without a selection change or a full chat read", async () => {
  const item={id:"c1",epoch:1,title:"当前会话",activity:1700000001,sync:"off",modes:{},syncRevision:1};
  let edits=0;
  await withDraftDirectory(async ({dir,state,$,input})=>{
    const view=state.conversation;
    view.capabilities["shared-mirror"]=1;
    view.endpoints.push({id:"tg",instanceId:"pi1",channel:"telegram"});
    view.conversations[0].endpointIds.push("tg");
    view.activeDirectory={...item};
    input.value="保留草稿";
    $("#thread-query").value="当前";
    const quick=$("#thread-sync-state"), list=$("#thread-list");
    state.hostChoices.items=[{instance_id:"pi1",display_name:"Pi 办公"}];
    quick.options=[{value:"off"},{value:"results"},{value:"all"}];
    const draw=async()=>{dir.update();await new Promise(resolve=>setImmediate(resolve));};
    await draw();
    assert.equal(quick.value,"off");
    assert.ok(quick.options.every(o=>o.textContent.includes("Pi 办公")));
    assert.match(quick.ariaLabel,/Pi 办公/);
    assert.doesNotMatch(list.textContent,/TG/);
    quick.value="results";
    await quick.onchange();
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(quick.value,"results");
    assert.match(list.textContent,/TG/);
    view.endpoints.at(-1).paused=true;
    await draw();
    assert.match(list.textContent,/TG 暂停/);
    item.syncRevision++;
    item.modes={pi1:"off"};
    view.activeDirectory={...item};
    await draw();
    assert.equal(quick.value,"off");
    assert.doesNotMatch(list.textContent,/TG/);
    assert.equal(input.value,"保留草稿");
    assert.equal($("#thread-query").value,"当前");
    assert.equal(edits,1);
  },{
    refresh:async()=>false,
    api:async(_path,{body})=>{
      if (body.action==="directory") return {items:[{...item}],more:false};
      assert.equal(body.action,"sync");
      assert.equal(body.syncRevision,item.syncRevision);
      item.modes=body.modes;
      item.syncRevision++;
      edits++;
      return {};
    },
  });
});


test("refresh restores a public one-turn choice without persisting signed context or private fields", async () => {
  for (const choice of [{disabled:true}, {skill_id:"log-review",version:"1.2.3",profile:"review",source_id:"team"}]) {
    let restored;
    await withDraftDirectory(({dir, state, backing, input}) => {
      dir.update();
      input.value = "这条草稿不会自动发送";
      state.composerSkillChoice = {...choice, internal:"never-store"};
      dir.flushDraft();
      assert.equal(backing.size, 1);
      assert.doesNotMatch([...backing.values()][0], /never-store|signature/);
      input.value = "";
      state.composerSkillChoice = null;
      dir.restoreDraft();
      assert.equal(input.value, "这条草稿不会自动发送");
      assert.deepEqual(restored, choice);
      assert.equal(backing.size, 0);
    }, {restoreComposer(value){restored=value;}});
  }
});

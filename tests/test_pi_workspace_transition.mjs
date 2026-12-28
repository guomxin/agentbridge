import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createComposer} from '../agentbridge/workspace/static/workspace_forms.mjs';

const source = readFileSync(new URL('../agentbridge/workspace/static/workspace.js', import.meta.url), 'utf8');
function handler(name, next, bindings) {
  const start = source.indexOf(`async function ${name}(`);
  const end = source.indexOf(`async function ${next}(`, start + 1);
  assert.ok(start >= 0 && end > start);
  return new Function(...Object.keys(bindings), source.slice(start, end) + `\nreturn ${name}`)(...Object.values(bindings));
}
function deferred() {
  let resolve;
  const promise = new Promise(done => {resolve = done;});
  return {promise, resolve};
}

test('an immediate submit cannot consume a draft or reach either host while the default changes', async () => {
  const post = deferred(), history = deferred();
  const scope = {current:() => true, assertCurrent() {}}, selection = {value:'pi-office'}, input = {value:'两张原图'}, form = {elements:{message:input}};
  const state = {hostChanging:null, hostChoices:{default_instance_id:'openclaw-default', revision:1}, composerAttachments:[{id:'one'}]};
  const elements = {'#chat-form':form, '#workspace-host':selection};
  let submits=0;
  const {sendChat} = createComposer({state, executeChatMessage:() => {submits++;}});
  const change = handler('changeDefaultHost','reloadHostWorkspace',{state, sessionScope:scope, $:id => elements[id],
    conversations:{sync:() => {form.inert=Boolean(state.hostChanging);}},
    scopedApi:() => () => post.promise, reloadHostWorkspace:async () => {
      await history.promise;
      state.hostChoices={default_instance_id:'pi-office', revision:2}; return true;
    }, showHostChoices:() => {form.inert=false;}, toast() {}, friendlyError() {}});
  const switching=change();
  assert.equal(form.inert,true);
  await sendChat({preventDefault() {},currentTarget:form});
  post.resolve(); await Promise.resolve();
  await sendChat({preventDefault() {},currentTarget:form});
  assert.equal(submits,0); assert.equal(input.value,'两张原图'); assert.equal(state.composerAttachments.length,1);
  history.resolve(); await switching;
  assert.equal(form.inert,false); assert.equal(state.hostChoices.default_instance_id,'pi-office');
});

test('reloading history preserves edits made after the old view was cleared', async () => {
  const ready=deferred(), input={value:'原草稿'}, scope={current:() => true};
  const state={account:{id:'a'}, hostChoices:{default_instance_id:'pi-office'}, composerAttachments:[{id:'two'}]};
  const reload=handler('reloadHostWorkspace','enterWorkspace',{state, sessionScope:scope, $:() => input,
    enterWorkspace:() => {input.value=''; state.composerAttachments=[]; return ready.promise;},renderComposerAttachments() {}});
  const switching=reload();
  assert.equal(input.value,'原草稿');
  input.value='新编辑草稿'; ready.resolve(); assert.ok(await switching);
  assert.equal(input.value,'新编辑草稿'); assert.deepEqual(state.composerAttachments,[{id:'two'}]);
});

test('enterWorkspace reads saved scroll anchor only after loadHostChoices resolves the target host', async () => {
  const {createWorkspaceViewState} = await import('../agentbridge/workspace/static/workspace_navigation.mjs');
  const data = new Map();
  const storage = {getItem:k => data.get(k), setItem:(k,v) => data.set(k,v), removeItem:k => data.delete(k)};
  const state = {account:{accountId:'acc-1', username:'alice'}, hostChoices:{default_instance_id:'openclaw-default'}, hostChanging:null};
  const viewState = createWorkspaceViewState({storage, getAccountId:() => state.account?.accountId, getHostId:() => state.hostChoices?.default_instance_id || null});
  // Save a scrolled-up position on OpenClaw before switching to NanoBot.
  viewState.saveReading({top:320, atBottom:false, anchor:'oc-old-msg', offset:10});

  const order = [];
  let capturedReading = 'UNSET';
  const scope = {current:() => true, dispose() {}, child() { return this; }};
  const elements = {
    '#chat-messages': {addEventListener() {}, removeEventListener() {}},
    '#chat-new-content': {addEventListener() {}, removeEventListener() {}},
    '#auth-view': {hidden:false},
    '#app-view': {hidden:true},
    '#account-name': {textContent:''},
  };
  const start = source.indexOf('async function enterWorkspace(');
  const end = source.indexOf('async function logout(', start + 1);
  assert.ok(start >= 0 && end > start);
  const wrapped = new Function(
    'state', 'stopWorkspaceObservers', 'sessionScope', 'lifecycle', 'viewScope', 'resetWorkspaceState',
    'taskSearch', 'viewState', 'readingScroll', 'createReadingScroll', 'historyAutoload', 'createHistoryAutoload',
    'loadMoreHistory', 'historyPresentation', '$', 'inbox', 'loadHostChoices', 'switchView', 'loadTasks',
    'openTimelineStream', 'startWorkspaceObservers', 'loadGatewayStatus', 'onLoadChat',
    `let initialReading = "UNSET";
     function loadChat() { onLoadChat(initialReading); return Promise.resolve(); }
     ${source.slice(start, end)}
     return enterWorkspace;`
  )(
    state, () => {}, scope, {scope:() => scope}, scope, () => { state.hostChoices = null; },
    {restore() {}}, viewState, null, () => ({dispose() {}}), null, () => ({}),
    () => {}, () => ({pending:false}), id => elements[id], {start() {}},
    async () => { order.push('loadHostChoices'); state.hostChoices = {default_instance_id:'nanobot-office'}; },
    async () => { order.push('switchView'); return true; },
    () => { order.push('loadTasks'); },
    () => {}, () => {}, () => {},
    reading => { order.push('loadChat'); capturedReading = reading; },
  );
  await wrapped(state.account);
  assert.deepEqual(order, ['loadHostChoices', 'switchView', 'loadTasks', 'loadChat']);
  assert.equal(capturedReading, null);
  // OpenClaw's saved reading anchor must still be intact.
  state.hostChoices = {default_instance_id:'openclaw-default'};
  assert.equal(viewState.reading().anchor, 'oc-old-msg');
});

test('first and active shared turns keep the question, assistant choice and attachments', async () => {
  const field={}, container={replaceChildren(){}};
  const sent=[];
  const state={composerAttachments:[], conversation:{create:'new', capabilities:{unified:true}}};
  const {sendChat}=createComposer({state, $:id => id === '#composer-attachments' ? container : field,
    executeChatMessage:(...args) => sent.push(args), openToday:assert.fail, queryOaPending:assert.fail, toast:assert.fail,
    skillPicker:{ready:()=>true, clear() {state.composerSkillChoice=null;}}});
  for (const value of ['今日清单','查询我的 OA 待办']) {
    await sendChat({preventDefault(){},currentTarget:{elements:{message:{value}}}});
    assert.equal(sent.at(-1)[0],value);
  }
  state.conversation={activeId:'shared'};
  const file={fileName:'one.png', mimeType:'image/png', sharedConversation:'shared'};
  state.composerAttachments=[file];
  state.composerSkillChoice={mode:'disabled'};
  await sendChat({preventDefault(){},currentTarget:{elements:{message:{value:'按原题核对'}}}});
  assert.deepEqual(sent.at(-1)[2],[file]);
  assert.deepEqual(sent.at(-1)[7],{mode:'disabled'});
});

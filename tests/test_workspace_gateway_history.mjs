import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { historyMessageKey, parseTimestampMilliseconds, textHash } from "../agentbridge/workspace/static/workspace_results.mjs";
import { historyEvidenceForRun } from "../agentbridge/workspace/gateway_run_guard.mjs";
import { createDocument } from "./workspace_dom_fixture.mjs";
import { createChatStream } from "../agentbridge/workspace/static/workspace_stream.mjs";
import { createLifecycle } from "../agentbridge/workspace/static/workspace_lifecycle.mjs";
import { createLegacyTimeline } from "../agentbridge/workspace/static/workspace_legacy_timeline.mjs";

const vectors = JSON.parse(readFileSync(new URL("./fixtures/workspace_gateway_history_vectors.json", import.meta.url), "utf8"));
for (const vector of vectors) {
  test(`authoritative history: ${vector.name}`, () => {
    assert.deepEqual(historyEvidenceForRun(vector.payload, vector.runId, vector.sessionKey), vector.expected);
  });
}

test("a timed-out reply opens only the original task from the stream or restored timeline", async () => {
  const document = createDocument(), scope = createLifecycle().scope(), opened = [];
  const state = {activeStreams:new Map(), liveMessages:new Map(), syncedMessages:new Map()};
  const live = {item:document.createElement("article"), text:document.createElement("p"), actions:document.createElement("div")};
  const bindings = {document, state, renderSkillTrialStatus() {}, ensureLiveMessage:() => live,
    scrollChat() {}, addLiveProgress() {}, customRenderChatTimeline() {},
    customMessageElement:() => document.createElement("article"),
    switchView:async view => assert.equal(view, "tasks"), loadTaskDetail:async (id, options) => {
      assert.deepEqual(options, {fromWaiting: true});
      opened.push(id);
    }};
  const ui = createLegacyTimeline(bindings);
  const waitingTaskId = "01234567-89ab-cdef-abcd-0123456789ab";
  const terminal = {runId:"original", state:"error", text:"智能体回复未确认", safeToRetry:false, waitingTaskId};
  const stream = createChatStream({...bindings, ...ui, getScope:() => scope, agentFailureMessage:text => text,
    fetchChatStreamResponse:async () => new Response("event: chat\ndata: " + JSON.stringify(terminal) + "\n\n")});
  await assert.rejects(stream.consumeChatStream({message:"synthetic", idempotencyKey:"original"}), {rendered:true});
  const entry = {entry_id:"answer", role:"assistant", message_key:"workspace:assistant:error:dispatch",
    text:terminal.text, payload:{workspaceDispatch:{runId:"original", state:"result_unknown", waitingTaskId}}};
  ui.reconcileOriginChatMessage(entry);
  ui.reconcileOriginChatMessage(entry);
  for (const root of [live.actions, state.syncedMessages.get("answer")]) {
    assert.equal(root.children.length, 1);
    assert.equal(root.children[0].textContent, "查看原任务");
    await root.children[0].events.click();
  }
  assert.deepEqual(opened, [waitingTaskId, waitingTaskId]);
  entry.payload.workspaceDispatch.waitingTaskId = "other/invalid";
  ui.reconcileOriginChatMessage({...entry, entry_id:"invalid"});
  assert.equal(state.syncedMessages.get("invalid").children.length, 0);
  scope.dispose();
});

function fixture() {
  const document = createDocument(), opened = [];
  const state = {historyMessages: new Map(), syncedMessages: new Map(), localMessages: new Map()};
  let history = [];
  const scope = {assertCurrent() {}, current: () => true};
  const functions = createLegacyTimeline({
    state, document,
    switchView: async view => assert.equal(view, "tasks"), loadTaskDetail: async id => opened.push(id),
    getScope: () => ({replace: () => scope}),
    scopedApi: () => async () => ({messages: history}),
    customMessageElement: message => Object.assign(document.createElement("article"),
      {dataset: {messageRole: message.role, messageTextHash: textHash(message.text)}}),
    customRenderChatTimeline() {},
    markWorkspaceTiming() {}, scheduleTaskSync() {},
    customHydrateSkillCards: async () => {}, isCancellation: () => false,
    getReadingScroll: () => null,
    toast: message => assert.fail(message),
  });
  return {state, opened, receive: functions.reconcileOriginChatMessage, ingest: functions.ingestTimelineEntry,
    async load(messages) {
      history = messages;
      state.legacyHistoryLoaded = false;
      await functions.loadLegacyHistory();
    }};
}

const oldMessage = {role: "user", text: "查询OA待办", timestamp: "2026-10-23T03:00:00Z"};
const quickQuery = (id = "quick-a") => ({entry_id: id, sequence: 30, role: "user", text: oldMessage.text,
  message_key: "workspace:quick-query:user:" + id, created_at: "2026-10-23T03:01:00Z"});
const gatewayEntry = () => ({...quickQuery("gateway"), message_key: "workspace:user:original-run", created_at: oldMessage.timestamp});

test("quick-query receipts keep distinct earlier Gateway messages and deduplicate only their own entry IDs", async () => {
  const f = fixture();
  await f.load([oldMessage]);
  f.receive(quickQuery());
  f.receive(quickQuery("quick-b"));
  f.receive(quickQuery());
  assert.equal(f.state.historyMessages.size, 1);
  assert.equal(f.state.syncedMessages.size, 2);
  assert.notEqual(f.state.syncedMessages.get("quick-a"), f.state.syncedMessages.get("quick-b"));
});

test("loading Gateway history after a quick-query receipt preserves its independent same-text message", async () => {
  const f = fixture();
  f.receive(quickQuery());
  await f.load([oldMessage]);
  await f.load([oldMessage]);
  assert.equal(f.state.historyMessages.size, 1);
  assert.equal(f.state.syncedMessages.size, 1);
});

test("a quick query synced from another endpoint cannot suppress local Gateway history", async () => {
  const f = fixture();
  const entry = {...quickQuery(), entry_type: "chat_message", source: {is_origin: false}};
  f.ingest(entry);
  f.ingest(entry);
  await f.load([oldMessage]);
  assert.equal(f.state.historyMessages.size, 1);
  assert.equal(f.state.syncedMessages.size, 1);
});

test("ordinary same-origin Gateway receipts still reconcile history and their local message", async () => {
  const f = fixture();
  await f.load([oldMessage]);
  f.state.localMessages.set("original-run", {dataset: {}});
  f.receive(quickQuery());
  f.receive(gatewayEntry());
  f.receive(gatewayEntry());
  assert.equal(f.state.historyMessages.size, 0);
  assert.equal(f.state.localMessages.size, 0);
  assert.equal(f.state.syncedMessages.size, 2);
});

test("ordinary Gateway receipts still suppress their own later legacy copy alongside quick queries", async () => {
  const f = fixture();
  f.receive(gatewayEntry());
  f.receive(quickQuery());
  await f.load([oldMessage]);
  assert.equal(f.state.historyMessages.size, 0);
  assert.equal(f.state.syncedMessages.size, 2);
});

test("verified work log recovery on Workspace or synced private chat only opens the original task", async () => {
  for (const web of [true, false]) {
    const f = fixture(), taskId = "01234567-89ab-cdef-abcd-0123456789ab";
    const entry = {...gatewayEntry(), entry_type:"chat_message", text:"找回2026-08-30的工作日志填写卡",
      source:{is_origin:web, client_type:web ? "web" : "telegram"}, referenceable:!web,
      workLogRecovery:{state:"waiting", taskId}};
    f.ingest(entry);
    f.ingest(entry);
    const item = f.state.syncedMessages.get(entry.entry_id);
    assert.equal(item.children.length, web ? 1 : 2);
    const [button] = item.workLogRecovery.children;
    assert.equal(button.textContent, "查看原任务");
    await button.events.click();
    assert.deepEqual(f.opened, [taskId]);
    for (const state of ["expired", "unknown", "ambiguous", "changed", "unavailable"]) {
      f.ingest({...entry, workLogRecovery:{state, taskId}});
      assert.equal(item.workLogRecovery.children.length, 0);
    }
    f.ingest({...entry, workLogRecovery:undefined, payload:{workLogRecovery:entry.workLogRecovery}});
    assert.equal(item.children.length, web ? 0 : 1);
  }
});

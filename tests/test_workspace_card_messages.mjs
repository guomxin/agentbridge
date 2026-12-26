import test from "node:test";
import assert from "node:assert/strict";
import { createResultView, completedInteractionPresentation as presentation,
  taskCardStatusMessage as batchMessage, taskCardStatusForInteraction as cardStatus,
  taskPlanFailurePresentation as failurePresentation, parseTimestampMilliseconds } from "../agentbridge/workspace/static/workspace_results.mjs";
import { createTaskCards } from "../agentbridge/workspace/static/workspace_cards.mjs";
import { createDocument, descendants } from "./workspace_dom_fixture.mjs";

test("refreshed timeline preserves user-before-task order within the same millisecond", () => {
  const user = parseTimestampMilliseconds("2026-10-23T02:24:23.516143+00:00");
  const task = parseTimestampMilliseconds("2026-10-23T02:24:23.516251+00:00");
  assert.ok(task > user);
  assert.equal(user, parseTimestampMilliseconds("2026-10-23T10:24:23.516143+08:00"));
  assert.equal(parseTimestampMilliseconds("2026-10-23T02:24:23.516Z"), Date.parse("2026-10-23T02:24:23.516Z"));
  assert.equal(parseTimestampMilliseconds("1792722263516"), 1792722263516);
  assert.ok(Number.isNaN(parseTimestampMilliseconds("invalid")));
});

test("database CSV artifacts expose only valid authenticated download paths", () => {
  const node = (tag = "div") => ({tag, children: [], append(...items) { this.children.push(...items); }});
  const { appendArtifactList: render } = createResultView({ document: { createElement: node } });
  const path = `/api/database/reports/taihua_primary/${"a".repeat(32)}/download`;
  for (const [type, url, state, allowed] of [
    ["database_csv", path, "ready", true],
    ["database_csv", path + "?artifact_id=01234567-89ab-cdef-0123-456789abcdef", "ready", true],
    ["database_csv", path + "?artifact_id=../wrong", "ready", false],
    ["database_csv", path, "expired", false],
    ["database_csv", path.replace("taihua_primary", "../other"), "ready", false],
    ["database_csv", "javascript:alert(1)", "ready", false],
    ["taihua_personal_csv", `/api/analytics/reports/${"a".repeat(32)}/download`, "ready", false],
  ]) {
    const root = node();
    render(root, [{artifact_type: type, download_url: url, state, filename: "report.csv"}]);
    const flatten = (n) => [n, ...n.children.flatMap(flatten)];
    const links = flatten(root).filter(n => n.tag === "a");
    assert.equal(links.length, allowed ? 1 : 0);
    if (allowed) assert.equal(links[0].href, url);
  }
});

test("CSV entry and report expiry update while the page stays open without rerunning a query", () => {
  const document = createDocument(), root = document.createElement("div");
  let current = Date.parse("2026-11-05T00:00:00Z"), serial = 0;
  const pending = new Map(), renewed = [];
  const timers = {setTimeout(fn) {pending.set(++serial, fn); return serial;}, clearTimeout(id) {pending.delete(id);}};
  const runTimer = () => {const [id, fn] = pending.entries().next().value; pending.delete(id); fn();};
  const {appendArtifactList: render} = createResultView({document, timers, now: () => current,
    reissueArtifact: (...args) => renewed.push(args)});
  render(root, [{artifact_type:"database_csv", artifact_id:"artifact", filename:"原报告.csv", state:"ready",
    byte_size:128, download_url:`/api/database/reports/equipment/${"a".repeat(32)}/download`,
    expires_at:new Date(current + 10).toISOString(), report_expires_at:new Date(current + 20).toISOString(),
    report_state:"ready", can_reissue:true}], {taskId:"task"});
  assert.equal(descendants(root).filter(n => n.tag === "a").length, 1);
  assert.match(root.textContent, /原报告保留至.*下载入口有效至/);
  current += 11; runTimer();
  assert.equal(descendants(root).filter(n => n.tag === "a").length, 0);
  assert.match(root.textContent, /下载入口已过期.*原报告保留至/);
  const button = descendants(root).find(n => n.tag === "button");
  assert.equal(button.textContent, "续取原报告下载");
  button.events.click();
  assert.equal(renewed[0][0], "task"); assert.equal(renewed[0][1], "artifact");
  current += 10; runTimer();
  assert.match(root.textContent, /原报告保留期已结束/);
  assert.equal(descendants(root).filter(n => n.tag === "button").length, 0);
  assert.equal(pending.size, 0);
});

test("unavailable CSV keeps its name and offers neither a link nor renewal", () => {
  const document = createDocument(), root = document.createElement("div");
  const {appendArtifactList: render} = createResultView({document});
  render(root, [{artifact_type:"database_csv", artifact_id:"artifact", filename:"原报告.csv",
    state:"expired", report_state:"unavailable", can_reissue:false}], {taskId:"task"});
  assert.match(root.textContent, /原报告.csv.*原报告当前不可用/);
  assert.equal(descendants(root).filter(n => ["button", "a"].includes(n.tag)).length, 0);
  assert.doesNotMatch(root.textContent, /报告已过期/);
});
test("terminal business results take precedence over interaction state", () => {
  for (const status of ["succeeded", "failed", "partially_succeeded", "outcome_unknown", "canceled"]) {
    for (const state of ["superseded", "pending", "completed", "expired"]) {
      assert.equal(cardStatus(state, status), status);
    }
  }
  assert.equal(cardStatus("superseded", "waiting_user"), "superseded");
  assert.equal(cardStatus("completed", "running"), "running");
  assert.equal(cardStatus("completed", "waiting_user"), "waiting_user");
  assert.notEqual(cardStatus("completed", undefined), "succeeded");
});

test("pending OA query describes a read while selected preparation keeps its item count", () => {
  for (const status of ["active", "running"]) {
    assert.equal(batchMessage(status, {preparation: {
      kind: "oa_pending_query", state: "pending", selectedCount: 0,
    }}), "正在查询最新 OA 待办，请稍候。");
    for (const kind of ["oa_pending_prepare", undefined]) {
      assert.match(batchMessage(status, {preparation: {kind, state: "pending", selectedCount: 3}}),
        /已选的 3 项待办准备办理界面/);
    }
  }
  for (const status of ["succeeded", "failed", "canceled", "expired", "waiting_user"]) {
    assert.doesNotMatch(batchMessage(status, {preparation: {
      kind: "oa_pending_query", state: "pending", selectedCount: 0,
    }}), /正在查询|准备办理界面/);
  }
});

test("public query kind identifies pending and empty completed query cards without raw commands or title matching", () => {
  const document = createDocument();
  const node = (tag = "div") => document.createElement(tag);
  const state = {taskCards: new Map(), taskCardMeta: new Map()};
  const cards = createTaskCards({document, state, $: () => node(),
    setTimelineNode() {}, appendArtifactList() {}});
  const result = {task: {task_id: "query", title: "自定义标题", status: "active", version: 1,
    summary: {preparation: {kind: "oa_pending_query", state: "pending", selectedCount: 0}}},
    events: [], actionableResults: []};
  cards.upsertTaskCard(result, {render: false});
  const card = [...state.taskCards.values()][0];
  assert.equal(card.children[0].children[0].children[1].textContent, "OA 待办查询");
  assert.equal(card.children[1].textContent, "正在查询最新 OA 待办，请稍候。");
  cards.upsertTaskCard({...result, task: {...result.task, status: "succeeded", version: 2,
    summary: {preparation: {kind: "oa_pending_query", state: "succeeded", selectedCount: 0}}}}, {render: false});
  assert.equal(card.children[0].children[1].textContent, "已查询");
  assert.equal(card.children[1].textContent, "查询已完成，请查看本次查询结果。");
});

test("stopped batch separates an unknown result from confirmed failures and unprocessed items", () => {
  const batch = {
    totalCount: 3, succeededCount: 2, failedCount: 1, skippedCount: 0,
    state: "outcome_unknown", currentOrdinal: 3,
    currentItem: { ordinal: 3, state: "outcome_unknown", display: { title: "【HR】补签申请单-测试员工" } },
  };
  const message = batchMessage("outcome_unknown", { batch });
  assert.match(message, /共 3 条.*成功 2 条.*失败 0 条.*结果未知 1 条.*未处理 0 条/);
  assert.match(message, /第 3 条.*测试员工.*结果待核对/);
  assert.match(message, /不要重复提交/);
  assert.doesNotMatch(message, /剩余 0|全部完成/);
  assert.match(batchMessage("outcome_unknown", { batch: { ...batch, totalCount: 5 } }), /未处理 2 条/);
  assert.match(batchMessage("partially_succeeded", { batch: { ...batch, state: "partially_succeeded", totalCount: 5 } }), /失败 1 条.*结果未知 0 条.*未处理 2 条/);
});
test("batch progress distinguishes a single completed item from the whole batch", () => {
  const batch = { totalCount: 23, succeededCount: 4, currentOrdinal: 5, state: "waiting_user" };
  assert.match(batchMessage("waiting_user", { batch }), /4\/23.*19.*第 5 条/);
  assert.match(batchMessage("succeeded", { batch: { ...batch, state: "succeeded" } }), /全部完成.*23/);
  assert.match(batchMessage("outcome_unknown", { batch: { ...batch, state: "outcome_unknown" } }), /批次已停止/);
});

test("completed input and credential cards describe the step, not business success", () => {
  const fields = presentation({ state: "completed", type: "business_input" });
  assert.equal(fields.label, "字段已提交");
  assert.match(fields.message, /不代表业务已提交/);
  const login = presentation({ state: "completed", type: "credential" });
  assert.equal(login.label, "认证已完成");
  assert.match(login.message, /原任务结果/);
});

test("completed authorization describes consent without claiming business success", () => {
  const approval = presentation({ state: "completed", type: "execution_authorization" });
  assert.equal(approval.label, "已授权");
  assert.match(approval.message, /业务结果以任务核验为准/);
});

test("an authorized batch card and its task detail expose the unconfirmed item", () => {
  const document = createDocument();
  const node = (tag = "div") => document.createElement(tag);
  const detail = node();
  const state = { taskCards: new Map(), taskCardMeta: new Map() };
  const cards = createTaskCards({
    document: { createElement: node }, state,
    $: selector => selector === "#task-detail" ? detail : node(),
    setTimelineNode() {}, appendArtifactList() {},
  });
  const result = {
    task: { task_id: "batch", status: "outcome_unknown", summary: { batch: {
      totalCount: 3, succeededCount: 2, failedCount: 1, state: "outcome_unknown", currentOrdinal: 3,
      currentItem: { ordinal: 3, display: { title: "【HR】补签申请单-测试员工" } },
    } } },
    interaction: { interactionId: "approval", state: "completed", type: "execution_authorization" },
    events: [],
  };
  cards.upsertTaskCard(result, { render: false });
  const card = [...state.taskCards.values()][0];
  assert.match(card.className, /outcome_unknown/);
  assert.equal(card.children[0].children[1].textContent, "结果待核对");
  assert.match(card.textContent, /已授权/);
  assert.match(card.children[1].textContent, /成功 2 条.*结果未知 1 条.*测试员工/);
  cards.renderTaskDetail(result);
  const text = n => [n.textContent || "", ...n.children.map(text)].join(" ");
  assert.match(text(detail), /批量结果.*结果未知 1 条.*测试员工/);
});

test("pending, failed and canceled input cards retain their actual state", () => {
  for (const state of ["pending", "processing", "failed", "declined", "expired"]) {
    assert.equal(presentation({ state, type: "business_input" }), null);
  }
  assert.equal(presentation(null), null);
});

test("incomplete source plan shows safe stop with source counts and no business write", () => {
  const result = failurePresentation({
    terminalReason: "PLAN_SOURCE_INCOMPLETE",
    resultProjection: { result: { source_summaries: [
      { collection: "done", status: "partial", scanned_count: 50, coverage: { sourceQueryTotal: 100 } },
      { collection: "sent", status: "complete", scanned_count: 0 },
    ] } },
  });
  assert.equal(result.label, "已安全停止");
  assert.match(result.message, /OA 已办.*50.*100.*未进入业务写入/);
  assert.doesNotMatch(result.message, /OA 已发/);
  assert.equal(failurePresentation({ terminalReason: "OTHER" }), null);
});


test("Skill cards distinguish rule loading from business success and render text safely", () => {
  const node = () => ({ children: [], append(...items) { this.children.push(...items); } });
  const { renderSkillCard: render } = createTaskCards({
    document: { createElement: node }, setTimelineNode() {},
  });
  const success = render({name: "<img onerror=bad>", status: "succeeded", profile: "fill", version: "1.0.0"});
  assert.equal(success.children[0].textContent, "业务助手 · <img onerror=bad>");
  assert.equal(success.children[1].textContent, "已加载");
  assert.match(success.children[2].textContent, /准备填写.*业务执行结果请查看后续任务/);
  const failure = render({name: "助手", status: "rejected", message: "未分配"});
  assert.equal(failure.children[1].textContent, "加载失败");
  assert.equal(failure.children[2].textContent, "未分配");
});

test("OA reports group only trusted pure continuations and retain mixed or failed task cards", () => {
  const document=createDocument(), chat=document.createElement("main");
  const state={account:{accountId:"account-a"},taskCards:new Map(),taskCardMeta:new Map(),queryGroupOpen:new Map()};
  const {groupQueryCards}=createResultView({document,state,openTask(){}});
  const cards=createTaskCards({document,state,$:()=>chat,setTimelineNode(){},appendArtifactList(){},renderTaskPlan(){}});
  const report={schema_version:"agentbridge.oa_history_query.v1",query_id:"query-one",collection:"done",state:"complete",
    progress:{source_total:1,scanned_count:1,matched_count:1,details_checked:1,details_failed:0},
    coverage:{status:"complete",scan_complete:true,details_complete:true},items:[{affair_id:"one",title:"only report row"}],has_more:false};
  const base={task:{task_id:"first",status:"succeeded",version:1,title:"用户的初始查询"},oaHistoryQuery:report,events:[]};
  cards.upsertTaskCard(base,{render:false});
  const marker={queryId:report.query_id,eligible:true};
  for (const [id,extra] of [
    ["next",{oaHistoryGrouping:marker}],
    ["untrusted",{}],
    ["mismatch",{oaHistoryGrouping:{queryId:"different-query",eligible:true}}],
    ["file",{oaHistoryGrouping:marker,artifacts:[{filename:"report.csv"}]}],
    ["older-file",{oaHistoryGrouping:marker,artifactsHasMore:true}],
    ["interaction",{oaHistoryGrouping:marker,interactions:[{interactionId:"input",type:"business_input",state:"completed"}]}],
    ["batch",{oaHistoryGrouping:marker,batch:{batchId:"batch",items:[]}}],
    ["failed",{oaHistoryGrouping:marker,task:{...base.task,status:"failed"}}],
  ]) cards.upsertTaskCard({...base,...extra,task:{...base.task,...extra.task,task_id:id}},{render:false});
  const output=groupQueryCards([...state.taskCards.values()]);
  assert.equal(output.length,8);
  assert.equal(output[0],state.taskCards.get("first:summary"));
  assert.equal(output[0].dataset.oaHistoryGroupCount,"2");
  assert.equal(output[0].dataset.oaHistoryScope,"account-a");
  assert.ok(!output.includes(state.taskCards.get("next:summary")));
  for (const id of ["untrusted","mismatch","file","older-file","interaction","failed"])
    assert.ok(output.includes(state.taskCards.get(`${id}:summary`)),id);
});

test("partial OA stops keep expiry, cancellation and supersession separate from failure", () => {
  for (const [state, label] of [["expired","已过期"],["canceled","已取消"],["superseded","已被替换"]]) {
    const batch = {systemId:"oa", totalCount:4, succeededCount:1, failedCount:1, skippedCount:0,
      state:"partially_succeeded", currentOrdinal:2, currentItem:{ordinal:2, state, display:{title:"合成事项"}}};
    const text = batchMessage(batch.state, {batch});
    assert.match(text, /成功 1 条.*失败 0 条.*结果未知 0 条.*未处理 2 条/);
    assert.ok(text.includes(label + " 1 条") && text.includes("第 2 条「合成事项」的卡片" + label));
    assert.match(text, /先核对原事项。不要重复办理已成功项/);
    assert.doesNotMatch(text, /失败 1 条|全部完成|重新提交|重新发起/);
  }
});

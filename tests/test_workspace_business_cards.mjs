import test from "node:test";
import assert from "node:assert/strict";
import { createTaskCards } from "../agentbridge/workspace/static/workspace_cards.mjs";
import { reconcileChildren } from "../agentbridge/workspace/static/workspace_dom.mjs";
import { createDocument, descendants } from "./workspace_dom_fixture.mjs";

function fixture(options = {}) {
  const document = createDocument(), chat = document.createElement("main"), detail = document.createElement("main");
  const state = {taskCards:new Map(), taskCardMeta:new Map()};
  const cards = createTaskCards({document, state, $: selector => selector === "#task-detail" ? detail : chat,
    setTimelineNode() {}, appendArtifactList() {}, scrollChat() {},
    renderChatTimeline() { reconcileChildren(chat, [...state.taskCards.values()]); }, ...options});
  return {document, chat, detail, state, ...cards};
}
function interaction(id, type="business_input", state="pending") {
  return {interactionId:id, type, state, title:`事项 ${id}`, message:"核对当前事项", presentation:{url:`https://cards.example.test/${id}`}};
}
function result(version, status, interactions) {
  return {task:{task_id:"task", version, status, title:"审批待办", created_at:"2026-10-13T10:00:00Z"}, interactions,
    interaction:interactions.at(-1), events:[]};
}
const findClass = (root, name) => descendants(root).find(node => node.className.split(" ").includes(name));
const links = root => descendants(root).filter(node => node.tag === "a" && !node.hidden);

test("an expired OA card is separate from a later verified node and cannot start a new decision", () => {
  const f = fixture({probeRecovery:assert.fail, prepareRecovery:assert.fail});
  const r = result(1, "expired", [interaction("old", "business_input", "expired")]);
  r.task.summary = {preparation:{kind:"oa_pending_prepare"}};
  const observedAt = "2026-10-14T08:30:00Z";
  r.oaExpiredInput = {card:"expired_unsubmitted", scope:"single", evidence:{
    status:"verified_in_other_task", method:"complete_pending_absence_and_done_identity", observedAt}};
  f.upsertTaskCard(r);
  f.renderTaskDetail(r);
  assert.match(findClass(f.detail, "eyebrow").textContent, /过期/);
  assert.match(f.detail.textContent, /原核对卡已过期，本卡未提交/);
  assert.match(f.detail.textContent, /事项后续.*另一任务办完此节点.*待办.*已办.*核验时间.*2026/);
  assert.doesNotMatch(f.chat.textContent + f.detail.textContent, /请重新发起|确认并审批/);
  assert.equal(links(f.detail).length, 0);
  r.oaExpiredInput.evidence = null;
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /缺少可核实的后续记录/);
  assert.doesNotMatch(f.detail.textContent, /另一任务办完|核验时间/);
  r.task.status = "outcome_unknown";
  f.renderTaskDetail(r);
  assert.doesNotMatch(f.detail.textContent, /本卡未提交|事项后续/);
});

test("an expired OA batch shows the first item's snapshot only and downgrades a stale list", () => {
  const f = fixture();
  const r = result(1, "expired", [interaction("old", "business_input", "expired")]);
  r.task.summary = {batch:{systemId:"oa", state:"expired", currentOrdinal:1, totalCount:3, failedCount:1,
    currentItem:{ordinal:1, state:"expired", display:{title:"第一条"}}}};
  const now = Date.now();
  r.oaExpiredInput = {card:"expired_unsubmitted", scope:"first_item", evidence:{
    status:"listed", method:"oa.workflow.pending.list", observedAt:new Date(now-2000).toISOString(),
    expiresAt:new Date(now+60000).toISOString()}};
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /第 1 项后续.*最近一次查询时.*未复核流程详情.*清单查询时间/);
  assert.doesNotMatch(f.detail.textContent, /失败 1 条|批量事项全部完成/);
  r.oaExpiredInput.evidence.expiresAt = new Date(now-1000).toISOString();
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /历史清单.*清单已过期，当前状态待核对/);
  assert.doesNotMatch(f.detail.textContent, /最近一次查询时/);
  assert.equal(links(f.detail).length, 0);
});

test("shared detail keeps its private field link and offers continuation only for its own active task", async () => {
  const calls = [];
  const f = fixture({continueTask:task => calls.push(task.task_id)});
  const r = result(1, "waiting_user", [interaction("field")]);
  const task = {taskId:"task", code:"12345678", status:"waiting_user", kind:"fill"};
  const actions = () => descendants(f.detail).filter(n => n.tag === "button" && !n.hidden && n.textContent === "继续原任务");
  f.state.conversation = {activeId:"a", messages:[{role:"assistant", task}]};
  f.renderTaskDetail(r);
  assert.equal(links(f.detail).length, 1);
  const [resume] = actions();
  await resume.events.click();
  assert.deepEqual(calls, ["task"]);
  f.state.conversation.messages = [];
  await resume.events.click();
  assert.deepEqual(calls, ["task"]);
  f.renderTaskDetail(r);
  assert.equal(actions().length, 0);
  f.state.conversation.messages = [{role:"assistant", task}];
  f.renderTaskDetail(result(2, "outcome_unknown", []));
  assert.equal(actions().length, 0);
  assert.equal(links(f.detail).length, 0);
});

test("the shared pending list keeps target selection in the same conversation", () => {
  const f = fixture({prepareTargets:assert.fail});
  const r = result(1, "succeeded", []);
  const task = {taskId:"task", code:"12345678", status:"succeeded", kind:"query"};
  r.actionableResults = [{sourceTaskId:"task", operationId:"operation", coverage:"complete",
    targets:[{targetKey:"target", title:"仅供合成测试", enabled:true}]}];
  f.state.conversation = {activeId:"a", messages:[{role:"assistant", task}]};
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /回到共享会话/);
  assert.equal(findClass(f.detail, "actionable-result-row"), undefined);
  f.state.conversation = null;
  f.renderTaskDetail(r);
  assert.ok(findClass(f.detail, "actionable-result-row"));
});

test('an old task keeps its creation position after a newer event first seeds its metadata',()=>{
  const positions=[],f=fixture({setTimelineNode:(node,value)=>positions.push(value)});
  f.state.taskCardMeta.set('task:summary',{createdAt:'2026-11-05T09:00:00Z',sequence:500});
  const r=result(1,'succeeded',[]);f.upsertTaskCard(r);
  assert.equal(positions.at(-1).createdAt,r.task.created_at);
  r.task.version++;r.task.updated_at='2026-11-05T10:00:00Z';f.upsertTaskCard(r);
  assert.equal(positions.at(-1).createdAt,r.task.created_at);
});

test('partial OA query cards and details show accurate coverage beside a long preserved history',()=>{
  const f=fixture({refreshQuery:async()=>({taskId:'new-query'})});
  for(let i=0;i<160;i++){
    const old=result(1,'succeeded',[]);old.task={...old.task,task_id:`history-${i}`,title:`合成历史 ${i} ${'较长历史内容。'.repeat(20)}`};
    f.upsertTaskCard(old);
  }
  const r=result(1,'succeeded',[]);r.task.title='查询 OA 待办';
  r.task.summary={preparation:{kind:'oa_pending_query',state:'succeeded'}};
  r.actionableResults=[{sourceTaskId:'task',operationId:'partial-operation',coverage:'partial',
    coverageInfo:{returnedCount:9,reportedTotal:11,hasMore:true},targets:Array.from({length:9},(_,i)=>({
      targetKey:`partial-${i}`,title:`合成事项 ${i+1}`,workflowLabel:'只读待办',enabled:false,disabledReason:'查询尚未取全，仅供查看。'}))}];
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  const card=f.state.taskCards.get('task:summary');
  assert.equal(f.state.taskCards.size,161);
  assert.match(findClass(card,'application-card-status').textContent,/未取全/);
  assert.match(findClass(card,'application-card-copy').textContent,/已读取 9 项.*OA 报告共 11 项.*尚未取全/);
  assert.match(findClass(f.detail,'application-card-copy').textContent,/已读取 9 项.*OA 报告共 11 项.*尚未取全/);
  assert.equal(descendants(card).filter(node=>node.className==='actionable-result-row').length,9);
  const search=descendants(card).find(node=>node.type==='search');search.focus();
  r.task.version++;r.actionableResults[0]={...r.actionableResults[0],coverage:'complete',
    targets:r.actionableResults[0].targets.map(target=>({...target,enabled:true,disabledReason:null}))};
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.equal(f.document.activeElement,search);
  assert.equal(f.state.taskCards.size,161);
  assert.equal(findClass(card,'application-card-status').textContent,'已查询');
  assert.match(findClass(card,'application-card-copy').textContent,/本次查询返回 9 项/);
  assert.doesNotMatch(card.textContent,/尚未取全/);
});

test('complete empty OA query states zero pending items in both card and detail',()=>{
  const f=fixture(),r=result(1,'succeeded',[]);
  r.task.title='查询 OA 待办';r.actionableResults=[{sourceTaskId:'task',operationId:'empty-query',coverage:'complete',targets:[]}];
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.match(findClass(f.chat,'application-card-copy').textContent,/返回 0 项待办/);
  assert.match(findClass(f.detail,'application-card-copy').textContent,/返回 0 项待办/);
  assert.match(f.chat.textContent,/本次查询没有待办事项/);
});

test('bounded interaction history states its range while the current form stays independently actionable',()=>{
  const f=fixture(),current=interaction('current-after-100');
  const history=Array.from({length:100},(_,index)=>interaction(`old-${index}`,'business_input','completed'));
  const r=result(1,'waiting_user',[...history,current]);
  r.interactionsHasMore=true;r.interactionHistoryLimit=100;
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  for(const root of [f.chat,f.detail]) {
    assert.match(root.textContent,/办理记录（100，部分）/);
    assert.match(root.textContent,/仅显示前 100 条交互中的办理记录/);
    assert.match(root.textContent,/当前办理入口单独保留/);
    assert.ok(links(root).some(link=>link.href==='https://cards.example.test/current-after-100'));
    assert.ok(!links(root).some(link=>link.href?.includes('/old-')));
  }
  const disclosure=findClass(f.detail,'interaction-history');disclosure.open=true;
  r.task.version++;r.interactions=[history[0],current];r.interactionsHasMore=false;
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.equal(disclosure.open,true);assert.doesNotMatch(f.detail.textContent,/仅显示前|，部分/);
  assert.match(f.detail.textContent,/办理记录（1）/);
});

test('blocked remaining scope never presents an unverified range as zero matched or missing',()=>{
  const f=fixture(),r=result(1,'succeeded',[]);
  r.actionableResults=[{sourceTaskId:'task',operationId:'blocked-scope',coverage:'partial',
    coverageInfo:{returnedCount:9,reportedTotal:12,hasMore:true},targets:[],
    remaining:{blocked:true,requestedCount:0,matchedCount:0,missingCount:0,changedCount:0,items:[]}}];
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  for(const root of [f.chat,f.detail]) {
    assert.match(findClass(root,'application-card-copy').textContent,/原批次剩余范围尚未核验，未展示或开放办理/);
    assert.match(root.textContent,/待办来源已读取 9 项.*OA 报告共 12 项/);
    assert.doesNotMatch(root.textContent,/匹配 0 项|未找到 0 项|已读取 0 项|原批次剩余 0 项/);
    assert.equal(descendants(root).filter(node=>node.className==='actionable-result-row').length,0);
  }
});

test('a pending read without an active interaction asks to continue the query without inventing a form',()=>{
  const f=fixture(),r=result(1,'waiting_user',[]);
  r.task.summary={preparation:{kind:'oa_pending_query',state:'requires_user_action'}};
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  for(const root of [f.chat,f.detail]) {
    assert.equal((findClass(root,'application-card-status') || findClass(root,'eyebrow')).textContent,'查询待继续');
    assert.equal(findClass(root,'application-card-copy').textContent,'本次查询尚未完成，请查看进度并按提示继续，或稍后重新查询。');
    assert.doesNotMatch(root.textContent,/等待填写并确认|请.*密码|查询返回 0/);
    assert.equal(links(root).length,0);
  }
});

test('an actual query login interaction and a business confirmation retain their own prompts',()=>{
  for(const [kind,type,title,message] of [
    ['oa_pending_query','credential','登录 OA','请在原安全页面完成 OA 登录。'],
    ['oa_pending_prepare','business_input','核对业务单据','请核对材料并填写本次意见。'],
  ]) {
    const f=fixture(),current={...interaction('current',type),title,message},r=result(1,'waiting_user',[current]);
    r.task.summary={preparation:{kind,state:'requires_user_action'}};
    f.upsertTaskCard(r);f.renderTaskDetail(r);
    for(const root of [f.chat,f.detail]) {
      assert.equal((findClass(root,'application-card-status') || findClass(root,'eyebrow')).textContent,'等待确认');
      assert.match(root.textContent,new RegExp(title));
      assert.match(root.textContent,new RegExp(message));
      assert.doesNotMatch(root.textContent,/查询待继续|本次查询尚未完成/);
      assert.equal(links(root).length,1);
    }
  }
});

test('a prior query wait cannot replace terminal outcomes or a complete empty result',()=>{
  const f=fixture(),r=result(1,'waiting_user',[]);
  r.task.summary={preparation:{kind:'oa_pending_query',state:'requires_user_action'}};
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.match(f.chat.textContent,/查询待继续/);
  for(const status of ['failed','outcome_unknown','canceled','expired','succeeded']) {
    r.task={...r.task,status,version:r.task.version+1};
    r.actionableResults=status==='succeeded' ? [{sourceTaskId:'task',operationId:'empty',coverage:'complete',targets:[]}] : [];
    f.upsertTaskCard(r);f.renderTaskDetail(r);
    for(const root of [f.chat,f.detail]) assert.doesNotMatch(root.textContent,/查询待继续|本次查询尚未完成/);
  }
  assert.match(findClass(f.chat,'application-card-copy').textContent,/本次查询返回 0 项待办/);
  assert.match(findClass(f.detail,'application-card-copy').textContent,/本次查询返回 0 项待办/);
});

test("trusted single confirmation retains one form and one recorded decision while legacy steps stay distinct", () => {
  const f = fixture();
  const input = {...interaction("single"), confirmation: {mode: "single", state: "pending"},
    message: "提交意见后还需在独立授权卡中核对精确事项"};
  const r = result(1, "waiting_user", [input]);
  f.upsertTaskCard(r);
  assert.match(f.chat.textContent, /一次确认提交/);
  assert.doesNotMatch(f.chat.textContent, /独立授权卡/);
  r.task.version = 2; r.task.status = "running";
  input.state = "completed"; input.confirmation.state = "recorded";
  r.interactions.push({...interaction("authorization", "execution_authorization", "completed"),
    confirmation: {mode: "single", state: "recorded", sourceInteractionId: "single"}});
  f.upsertTaskCard(r);
  const history = findClass(f.chat, "interaction-history");
  assert.match(history.textContent, /办理记录（1）.*一次确认已记录.*无需再次授权/);
  assert.doesNotMatch(history.textContent, /字段已提交|后续授权卡|已授权/);
  assert.equal(links(f.chat).length, 0);
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /一次确认已记录/);
  assert.doesNotMatch(f.detail.textContent, /后续授权卡/);

  delete input.confirmation; delete r.interactions[1].confirmation;
  r.task.version = 3;
  f.upsertTaskCard(r);
  assert.match(history.textContent, /办理记录（2）.*字段已提交.*后续授权卡.*已授权/);
});

test("unknown outcome shows exact business title and bounded evidence with a closed read-only query action", async () => {
  const calls = [], continued = [], views = [];
  let finish;
  const f = fixture({makeFeedbackRequestKey: () => "original-query-key", continueTask: (...args) => continued.push(args),
    switchView: async name => views.push(name), refreshQuery: payload => {
      calls.push(payload); return new Promise(resolve => { finish = resolve; });
    }});
  const r = result(1, "outcome_unknown", []);
  r.businessTitle = "2026年第40、41周人工智能研发中心效能数据";
  r.businessExecution = {schemaVersion: "agentbridge.business-execution.v1", phase: "outcome_unknown",
    reason: "still_pending", lastObservedAt: "2026-10-23T01:02:03Z", submissionState: "invoked", readOnlyQuery: "oa_pending"};
  f.upsertTaskCard(r);
  assert.match(f.chat.textContent, /第40、41周.*该事项仍在 OA 待办中.*不要重复提交/s);
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /最近核验/);
  assert.match(f.detail.textContent, /已调用原始提交入口，仍须核验业务结果/);
  const button = descendants(f.detail).find(node => node.tag === "button" && node.textContent === "只读查询 OA 待办");
  const pending = button.events.click();
  assert.deepEqual(calls, [{requestKey: "original-query-key"}]);
  assert.equal(button.disabled, true);
  f.renderTaskDetail(r);
  assert.equal(button.disabled, true);
  await button.events.click();
  assert.equal(calls.length, 1);
  finish({taskId: "readonly-query"}); await pending;
  assert.equal(continued.length, 0);
  assert.deepEqual(views, ["chat"]);
  assert.match(f.detail.textContent, /查询待办不等于确认办理成功/);
  assert.equal(r.task.status, "outcome_unknown");
  r.task.version++;
  r.task.summary = {batch: {state: "outcome_unknown", totalCount: 3, succeededCount: 1, failedCount: 1,
    currentOrdinal: 2, currentItem: {ordinal: 2, display: {title: "效能数据"}}}};
  f.upsertTaskCard(r);
  assert.match(findClass(f.chat, "application-card-copy").textContent,
    /成功 1 条.*结果未知 1 条.*未处理 1 条.*该事项仍在 OA 待办中/);
});

test("an uncertain read-only query restores its original request key and never calls conversational continuation", async () => {
  const calls = []; let keys = 0;
  const f = fixture({makeFeedbackRequestKey: () => `query-${++keys}`, continueTask: () => assert.fail("unknown resumed"),
    refreshQuery: async payload => { calls.push(payload); throw new Error("PRIVATE_GATEWAY_ERROR"); }});
  const r = result(1, "outcome_unknown", []);
  r.businessExecution = {schemaVersion: "agentbridge.business-execution.v1", phase: "outcome_unknown", readOnlyQuery: "oa_pending"};
  f.renderTaskDetail(r);
  const button = descendants(f.detail).find(node => node.tag === "button" && node.textContent === "只读查询 OA 待办");
  await button.events.click(); await button.events.click();
  assert.deepEqual(calls, [{requestKey: "query-1"}, {requestKey: "query-1"}]);
  assert.match(f.detail.textContent, /重试恢复本次查询/);
  assert.doesNotMatch(f.detail.textContent, /PRIVATE_GATEWAY_ERROR/);
  delete r.businessExecution; r.task.version++;
  f.renderTaskDetail(r);
  assert.equal(button.hidden, true);
  assert.equal(descendants(f.detail).find(node => node.tag === "button" && node.textContent === "请到业务系统核对").disabled, true);
  assert.equal(button.disabled, true);
});

test("not-ready, failed and verified cards preserve their different submission meanings", () => {
  const f = fixture();
  const r = result(1, "failed", []);
  r.businessExecution = {schemaVersion: "agentbridge.business-execution.v1", phase: "not_submitted",
    reason: "body_loading", submissionState: "not_invoked"};
  f.upsertTaskCard(r); f.renderTaskDetail(r);
  assert.match(f.chat.textContent, /正文尚未加载就绪，本次尚未提交/);
  assert.match(f.detail.textContent, /未调用提交入口/);
  r.task.version++; r.businessExecution.reason = "page_loading";
  f.upsertTaskCard(r);
  assert.match(f.chat.textContent, /办理页面尚在加载，本次尚未提交/);
  r.task.version++; r.businessExecution.reason = "pre_submit_validation_failed";
  f.upsertTaskCard(r);
  assert.match(f.chat.textContent, /提交前核对未通过，本次尚未提交，授权未消耗/);
  r.task.version++; r.businessExecution = {...r.businessExecution, phase: "failed", reason: undefined};
  f.upsertTaskCard(r);
  assert.doesNotMatch(findClass(f.chat, "application-card-copy").textContent, /尚未提交|完成核验/);
  r.task.version++; r.task.status = "succeeded"; r.businessExecution = {...r.businessExecution, phase: "verified"};
  f.upsertTaskCard(r);
  assert.match(f.chat.textContent, /已取得本次业务操作的完成核验证据/);
});

test("one business container retains its position and readable steps across input, authorization and unknown", () => {
  const f = fixture();
  f.upsertTaskCard(result(1, "waiting_user", [interaction("input")]));
  const card = f.chat.children[0], link = links(card)[0];
  link.focus();
  f.upsertTaskCard(result(2, "waiting_user", [interaction("input")]));
  assert.equal(f.chat.children[0], card);
  assert.equal(links(card)[0], link);
  assert.equal(f.document.activeElement, link);
  f.upsertTaskCard(result(3, "waiting_user", [interaction("input", "business_input", "completed"), interaction("auth", "execution_authorization")]));
  assert.equal(f.state.taskCards.size, 1);
  assert.match(card.textContent, /字段已提交/);
  assert.deepEqual(links(card).map(n => n.href), ["https://cards.example.test/auth"]);
  const history = findClass(card, "interaction-history"); history.open = true;
  const auth = links(card)[0]; auth.focus();
  f.upsertTaskCard(result(4, "outcome_unknown", [interaction("input", "business_input", "completed"), interaction("auth", "execution_authorization", "completed")]));
  assert.equal(f.chat.children[0], card);
  assert.equal(history.open, true);
  assert.equal(links(card).length, 0);
  assert.match(findClass(card, "application-card-status").textContent, /结果待核对/);
  assert.match(history.textContent, /已授权/);
  assert.equal(f.document.activeElement.textContent, "查看核验详情");
  // A late waiting-user response must never restore a used authorization link.
  f.upsertTaskCard(result(2, "waiting_user", [interaction("auth", "execution_authorization")]));
  assert.equal(links(card).length, 0);
  assert.match(findClass(card, "application-card-status").textContent, /结果待核对/);
});

test("batch rows preserve independent states and current-only authorization while disclosures and focus survive refresh", () => {
  const f = fixture(), r = result(1, "waiting_user", [interaction("old"), interaction("current")]);
  r.batch = {batchId:"batch", currentOrdinal:3, totalCount:5, state:"waiting_user", items:[
    {itemId:"one",ordinal:1,state:"succeeded",display:{title:"已办一"}},
    {itemId:"two",ordinal:2,state:"succeeded",display:{title:"已办二"}},
    {itemId:"three",ordinal:3,state:"waiting_user",display:{title:"当前项"},interactionId:"current"},
    {itemId:"four",ordinal:4,state:"queued",display:{title:"之后一"}},
    {itemId:"five",ordinal:5,state:"queued",display:{title:"之后二"}},
  ]};
  f.upsertTaskCard(r);
  const card = f.chat.children[0], queue = findClass(card, "batch-queue");
  const row = descendants(queue).find(n => n.dataset.itemId === "one");
  queue.open = true; queue.children[0].focus();
  assert.deepEqual(links(card).map(n => n.href), ["https://cards.example.test/current"]);
  r.task.version = 2; r.task.status = "outcome_unknown";
  r.batch.state = "outcome_unknown"; r.batch.items[2].state = "outcome_unknown";
  f.upsertTaskCard(r);
  assert.equal(queue.open, true);
  assert.equal(f.document.activeElement, queue.children[0]);
  assert.equal(descendants(queue).find(n => n.dataset.itemId === "one"), row);
  const rows = descendants(queue).filter(n => n.dataset.itemId);
  assert.deepEqual(rows.map(n => n.dataset.state), ["succeeded", "succeeded", "outcome_unknown", "queued", "queued"]);
  assert.deepEqual(rows.map(n => findClass(n, "batch-item-result").textContent), ["已核验成功", "已核验成功", "结果待核对", "未处理", "未处理"]);
  assert.equal(links(card).length, 0);
  f.renderTaskDetail(r);
  const detailQueue = findClass(f.detail, "batch-queue"); detailQueue.open = true; detailQueue.children[0].focus();
  f.renderTaskDetail({...r, task:{...r.task, version:3}});
  assert.equal(findClass(f.detail, "batch-queue"), detailQueue);
  assert.equal(detailQueue.open, true);
  assert.equal(f.document.activeElement, detailQueue.children[0]);
});

test("parallel independent interactions remain available inside the same task and failures retire every action", () => {
  const f = fixture();
  const r = result(1,"waiting_user",[interaction("first"), interaction("second")]);
  f.upsertTaskCard(r);
  assert.equal(f.state.taskCards.size,1);
  assert.equal(links(f.chat).length,2);
  f.upsertTaskCard({...r,task:{...r.task,status:"failed",version:2}});
  assert.equal(links(f.chat).length,0);
  assert.match(findClass(f.chat,"interaction-history").textContent,/事项 first.*事项 second/);
});

test("a reopened plan only offers the current pending step and retires it when the original task changes", () => {
  const f = fixture({renderTaskPlan:() => f.document.createElement("section")});
  const current = interaction("current"), r = result(1,"waiting_user",[interaction("previous"), current]);
  r.task.current_interaction_id = "current";
  r.plan = {state:"waiting_user", currentStepKey:"draft",
    steps:[{stepKey:"draft", state:"waiting_user", interactionId:"current"}]};
  function check(expected) {
    r.task.version++;
    f.upsertTaskCard(r);
    f.renderTaskDetail(r);
    for (const root of [f.chat,f.detail]) assert.deepEqual(links(root).map(node => node.href), expected);
  }
  check(["https://cards.example.test/current"]);
  r.plan.currentStepKey = "other";
  check([]);
  r.plan.currentStepKey = "draft";
  r.plan.state = "outcome_unknown";
  check([]);
  r.plan.state = "waiting_user";
  for (const state of ["processing", "expired", "completed", "superseded"]) {
    current.state = state;
    check([]);
  }
  current.state = "pending";
  current.confirmation = {mode:"single", state:"recorded"};
  check([]);
  delete current.confirmation;
  for (const status of ["superseded", "outcome_unknown", "canceled", "expired", "succeeded"]) {
    r.task.status = status;
    check([]);
  }
});

test("reconciling timeline neighbours never detaches an unchanged focused control", () => {
  const document = createDocument(), root = document.createElement("main"), first = document.createElement("p"), card = document.createElement("article"), link = document.createElement("a");
  card.append(link); root.append(first,card); link.focus();
  const replacement = document.createElement("p");
  reconcileChildren(root,[replacement,card]);
  assert.equal(document.activeElement,link);
  assert.deepEqual(root.childNodes,[replacement,card]);
});

test("reopening the same detail after a loading placeholder rebuilds a usable current view", () => {
  const f = fixture(), r = result(1, "waiting_user", [interaction("current")]);
  f.renderTaskDetail(r);
  f.detail.replaceChildren(f.document.createElement("p"));
  f.renderTaskDetail(r);
  assert.match(f.detail.textContent, /审批待办/);
  assert.deepEqual(links(f.detail).map(node => node.href), ["https://cards.example.test/current"]);
});

test("trusted entry accepts local HTTP card servers but rejects remote HTTP, credentials and active URL schemes", () => {
  const f = fixture();
  let version = 0;
  for (const [url, allowed] of [
    ["http://127.0.0.1:58965/flow/input/test", true],
    ["http://localhost:58965/flow/input/test", true],
    ["http://[::1]:58965/flow/input/test", true],
    ["https://cards.example.test/flow/input/test", true],
    ["http://cards.example.test/flow/input/test", false],
    ["http://127.0.0.1.example.test/flow/input/test", false],
    ["https://user:password@cards.example.test/flow/input/test", false],
    ["javascript:alert(1)", false], ["data:text/html,bad", false],
    ["/flow/input/test", false],
  ]) {
    const step = interaction("entry"); step.presentation.url = url;
    const r = result(++version, "waiting_user", [step]);
    f.upsertTaskCard(r); f.renderTaskDetail(r);
    for (const root of [f.chat, f.detail]) {
      assert.equal(links(root).length, Number(allowed), url);
      if (allowed) assert.equal(links(root)[0].href, url);
    }
  }
});

const feedbackResult = (version=1) => ({...result(version, 'succeeded', []),
  skill: {name: '工作日报助手', version: '1.2.3', profile: 'single'}, feedback: {available: true, receipt: null}});
const feedbackNodes = root => {
  const panel = findClass(root, 'task-feedback');
  return {panel, form: findClass(panel, 'task-feedback-form'),
    textarea: descendants(panel).find(node => node.tag === 'textarea'),
    choices: descendants(panel).filter(node => node.tag === 'input'),
    button: descendants(panel).find(node => node.tag === 'button'),
    status: findClass(panel, 'task-feedback-status'), receipt: findClass(panel, 'task-feedback-receipt')};
};
const choose = (view, value) => { const input = view.choices.find(node => node.value === value); input.checked = true; input.events.change(); };
const comment = (view, value) => { view.textarea.value = value; view.textarea.events.input(); };
const submit = view => view.form.events.submit({preventDefault() {}});
const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => {resolve=a;reject=b;}); return {promise,resolve,reject}; };

test('feedback stays folded and optional, shows original assistant binding, and preserves unsaved input/focus on refresh', () => {
  const f = fixture({submitTaskFeedback: async () => {throw new Error('must not auto-submit');}}), r = feedbackResult();
  f.upsertTaskCard(r);
  const view = feedbackNodes(f.chat), textarea = view.textarea;
  assert.equal(view.panel.hidden, false); assert.equal(view.panel.open, false);
  assert.match(view.panel.textContent, /工作日报助手 · 版本 1\.2\.3 · 单项办理/);
  assert.doesNotMatch(view.panel.textContent, /（single）/);
  assert.equal(view.textarea.maxLength, 1000); assert.equal(view.button.disabled, true);
  view.panel.open = true; view.panel.events.toggle(); choose(view, 'incorrect'); comment(view, '本页未保存的说明'); textarea.focus();
  f.upsertTaskCard(feedbackResult(2));
  assert.equal(feedbackNodes(f.chat).textarea, textarea);
  assert.equal(f.document.activeElement, textarea);
  assert.equal(textarea.value, '本页未保存的说明'); assert.equal(view.panel.open, true);
  f.renderTaskDetail(feedbackResult(2));
  const detail = feedbackNodes(f.detail);
  assert.equal(detail.textarea.value, textarea.value); assert.equal(detail.panel.open, true);
  assert.equal(detail.choices.find(node => node.value === 'incorrect').checked, true);
  comment(detail, '详情里的修改'); assert.equal(textarea.value, '详情里的修改');
  f.renderTaskDetail(feedbackResult(3));
  assert.equal(feedbackNodes(f.detail).textarea, detail.textarea);
});

test('only terminal eligible tasks expose feedback and legacy tasks remain unchanged', () => {
  const f = fixture({submitTaskFeedback() {}}), r = feedbackResult();
  for (const [status, eligible, skill, expected] of [
    ['waiting_user',true,r.skill,false], ['running',true,r.skill,false], ['succeeded',false,r.skill,false],
    ['failed',true,null,false], ['outcome_unknown',true,r.skill,true], ['partially_succeeded',true,r.skill,true],
  ]) {
    r.task = {...r.task, status, version: r.task.version + 1}; r.skill = skill; r.feedback = {available: eligible, receipt: null};
    f.upsertTaskCard(r); assert.equal(!feedbackNodes(f.chat).panel.hidden, expected);
  }
});

test('one feedback request disables controls, lost response retries the exact payload and key, then updates card and detail receipt', async () => {
  const first = deferred(); const calls = []; let keys = 0;
  const receipt = {status:'recorded', feedback_id:'feedback-1', rating:'useful', comment:'保留评价', version:'1.2.3', profile:'single'};
  const f = fixture({makeFeedbackRequestKey: () => `key-${++keys}`,
    submitTaskFeedback: async (taskId, payload) => { calls.push({taskId,payload}); if (calls.length === 1) return first.promise; return {feedback:{available:false,receipt}}; }});
  f.upsertTaskCard(feedbackResult()); f.renderTaskDetail(feedbackResult());
  const view = feedbackNodes(f.chat); choose(view,'useful'); comment(view,'保留评价');
  const waiting = submit(view);
  assert.equal(view.button.disabled,true); assert.equal(view.textarea.disabled,true);
  assert.ok(view.choices.every(input => input.disabled)); assert.equal(feedbackNodes(f.detail).textarea.disabled,true);
  await submit(view); assert.equal(calls.length,1);
  first.reject(new TypeError('连接中断')); await waiting;
  assert.equal(view.textarea.value,'保留评价'); assert.equal(view.textarea.disabled,true);
  assert.equal(view.button.disabled,false); assert.equal(view.button.textContent,'重试保存评价');
  await submit(view);
  assert.deepEqual(calls[0],calls[1]); assert.equal(keys,1);
  assert.deepEqual(Object.keys(calls[1].payload).sort(),['comment','rating','requestKey']);
  for (const root of [f.chat,f.detail]) {
    const saved = feedbackNodes(root); assert.equal(saved.form.hidden,true); assert.equal(saved.receipt.hidden,false);
    assert.match(saved.receipt.textContent,/已保存评价 · 有帮助.*保留评价/);
  }
  f.upsertTaskCard(feedbackResult(2));
  assert.equal(feedbackNodes(f.chat).form.hidden,true,'late null receipt cannot reopen saved feedback');
  await submit(view); assert.equal(calls.length,2);
});

test('saved feedback is restored from GET after reload, and a conflict restores the server receipt safely', async () => {
  const receipt = {status:'recorded',feedback_id:'existing',rating:'not_applicable',comment:'<script>只是文字</script>',version:'1.2.3',profile:'single'};
  const saved = {...feedbackResult(),feedback:{available:false,receipt}};
  const reloaded = fixture({submitTaskFeedback() {}}); reloaded.upsertTaskCard(saved);
  assert.match(feedbackNodes(reloaded.chat).receipt.textContent,/不适用.*<script>只是文字<\/script>/);
  assert.ok(!descendants(reloaded.chat).some(node => node.tag === 'script'));
  assert.equal(feedbackNodes(reloaded.chat).panel.open,false);
  const f = fixture({makeFeedbackRequestKey: () => 'new-key', submitTaskFeedback: async () => {
    throw Object.assign(new Error('已有评价'),{status:409,code:'TASK_FEEDBACK_CONFLICT',feedback:{available:false,receipt}});
  }});
  f.upsertTaskCard(feedbackResult()); const view = feedbackNodes(f.chat); choose(view,'useful'); comment(view,'本页尚未保存'); await submit(view);
  assert.equal(view.form.hidden,true); assert.match(view.receipt.textContent,/不适用/);
  assert.equal(view.status.textContent,'这次使用已有另一份评价，以下为已保存内容。');
  assert.doesNotMatch(view.receipt.textContent,/本页尚未保存/);
});

test('feedback validates comment length locally and permits correction after explicit validation rejection', async () => {
  let calls = 0, keys = 0;
  const f = fixture({makeFeedbackRequestKey: () => `key-${++keys}`, submitTaskFeedback: async () => {
    calls++; throw Object.assign(new Error('说明无效'),{status:422});
  }});
  f.upsertTaskCard(feedbackResult()); const view = feedbackNodes(f.chat); choose(view,'incorrect');
  comment(view,'a'.repeat(1001)); await submit(view); assert.equal(calls,0); assert.equal(view.button.disabled,true);
  comment(view,'可以更正'); await submit(view); assert.equal(calls,1); assert.equal(view.textarea.disabled,false);
  comment(view,'已更正'); await submit(view); assert.equal(keys,2);
});

test('trusted business view metadata yields precise entry labels while mismatches retain generic input wording', () => {
  const f = fixture(); let version = 0;
  const profiles = [
    ['taihua.work_log.create','work_log','填写工作日志'],
    ['oa.meeting_room.application.create','meeting_room','选择会议室'],
    ['oa.leave.approval','approval','核对请假材料'],
    ['oa.meeting.create','meeting_room','安排会议'],
    ['oa.meeting_room.application.cancel','form','核对撤销申请'],
    ['oa.workflow.revoke','form','核对流程撤销'],
    ['oa.business_trip.save_draft','form','填写出差草稿'],
    ['oa.business_trip.submit','form','填写出差申请'],
    ['oa.leave.save_draft','form','填写请假草稿'],
    ['oa.leave.submit','form','填写请假申请'],
    ['oa.missed_punch.save_draft','form','填写补签草稿'],
    ['smartlight.alarm.remark.update','form','编辑告警备注'],
    ['oa.missed_punch.approval','approval','核对补签材料'],
    ['oa.efficiency_data.approval','approval','核对效能数据'],
    ['oa.travel_expense.approval','approval','核对差旅报销'],
    ['oa.business_trip.approval','approval','核对出差材料'],
    ['oa.labor_contract_renewal.approval','approval','核对合同续签'],
    ['oa.intellectual_property_declaration.approval','approval','核对知识产权材料'],
    ['oa.overtime.approval','approval','核对加班材料'],
    ['oa.resignation.approval','approval','核对离职材料'],
    ['oa.work_handover.approval','approval','核对交接材料'],
    ['oa.flight_application.approval','approval','核对乘机申请'],
    ['oa.standard_collaboration.approval','approval','核对协同事项'],
    ['oa.attendance_confirmation','approval','核对月度考勤'],
    ['oa.weekly_report.acknowledgement','approval','核对周报'],
  ];
  for (const [profileId,viewKind,expected] of profiles) {
    const view = {schemaVersion:'agentbridge.business-view.v1',profileVersion:'1',profileId,viewKind,
      entryLabel:'不可信文案',submitLabel:'确认并执行'};
    for (const [metadata,label] of [[view,expected],[{...view,profileVersion:'2'},'填写信息'],
      [{...view,profileId:'unknown'},'填写信息'],[{...view,profileId:'__proto__',viewKind:undefined},'填写信息'],
      [{...view,viewKind:'other'},'填写信息'],
      [{...view,schemaVersion:'other'},'填写信息'],[null,'填写信息']]) {
      const step = interaction('input'); step.display = {businessView:metadata};
      const r = result(++version,'waiting_user',[step]); f.upsertTaskCard(r); f.renderTaskDetail(r);
      assert.equal(links(f.chat)[0].textContent,label); assert.equal(links(f.detail)[0].textContent,label);
    }
    const auth = interaction('auth','execution_authorization'); auth.display = {businessView:view};
    f.upsertTaskCard(result(++version,'waiting_user',[auth]));
    assert.equal(links(f.chat)[0].textContent,'核对并确认');
  }
});

test("the primary action opens an existing trusted single-confirmation form without model continuation", async () => {
  const f = fixture({continueTask:() => assert.fail("form must not invoke model continuation")});
  const r = result(1, "waiting_user", [{...interaction("current"), confirmation:{mode:"single", state:"pending"}}]);
  f.renderTaskDetail(r);
  const action = links(f.detail)[0];
  assert.equal(action.textContent, "继续填写并确认");
  assert.equal(action.href, "https://cards.example.test/current");
  assert.equal(action.target, "_blank");
  assert.equal(links(f.detail).length, 1);
  for (const status of ["running", "succeeded", "failed", "expired", "canceled", "outcome_unknown"]) {
    r.task = {...r.task, version:r.task.version+1, status}; r.interactions[0].state="completed";
    f.renderTaskDetail(r);
    assert.equal(links(f.detail).length, 0);
    assert.doesNotMatch(f.detail.textContent, /继续任务/);
  }
});

test("the unknown primary action probes the exact original task while all-pending query stays secondary", async () => {
  const probes=[], queries=[], f=fixture({continueTask:() => assert.fail("unknown must not continue"),
    probeRecovery:async (...args) => {probes.push(args);return {status:"blocked",canPrepare:false,canExecute:false};},
    prepareRecovery:() => assert.fail("probe cannot prepare"), refreshQuery:payload => queries.push(payload)});
  const r=result(1,"outcome_unknown",[]);
  r.businessExecution={schemaVersion:"agentbridge.business-execution.v1",phase:"outcome_unknown",readOnlyQuery:"oa_pending"};
  f.renderTaskDetail(r);
  const primary=descendants(f.detail).find(node=>node.tag==="button" && node.textContent==="核对本事项");
  assert.equal(primary.className,"primary"); await primary.events.click();
  assert.equal(probes.length,1);assert.equal(probes[0][0],"task");assert.deepEqual(queries,[]);
  const query=descendants(f.detail).find(node=>node.tag==="button" && node.textContent==="只读查询 OA 待办");
  assert.equal(query.className,"secondary");
});

test("durable recovery completion becomes the current conclusion while the original unknown remains collapsed history", async () => {
  const opened=[], child="22222222-2222-2222-2222-222222222222";
  const f=fixture({switchView:async()=>{},loadTaskDetail:id=>opened.push(id)}), r=result(7,"outcome_unknown",[]);
  r.businessExecution={schemaVersion:"agentbridge.business-execution.v1",phase:"outcome_unknown",submissionState:"scheduled",readOnlyQuery:"oa_pending"};
  r.oaPendingRecovery={originalTaskId:"task",status:"recovery_succeeded",availability:"can_probe",canProbe:false,
    canPrepare:false,canExecute:false,nextAction:"open_recovery",recoveryTaskId:child,recoveryTaskStatus:"succeeded"};
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  const card=f.chat.children[0];
  assert.match(findClass(card,"application-card-status").textContent,/后续办理已完成/);
  assert.match(card.className,/succeeded/);
  assert.doesNotMatch(findClass(f.detail,"detail-grid").textContent,/结果待核对|尚不能证明请求发出/);
  const history=findClass(f.detail,"execution-history");
  assert.equal(history.open,false);assert.match(history.textContent,/首次尝试：结果待核对.*提交入口已排队/);
  const action=descendants(f.detail).find(node=>node.tag==="button" && node.textContent==="查看办理结果");
  await action.events.click();assert.deepEqual(opened,[child]);
  assert.equal(r.task.status,"outcome_unknown");
});

test("verified completion moves prior submission observation below the current result", () => {
  const f=fixture(),r=result(1,"succeeded",[]);
  r.businessExecution={schemaVersion:"agentbridge.business-execution.v1",phase:"verified",submissionState:"scheduled"};
  f.renderTaskDetail(r);
  assert.doesNotMatch(findClass(f.detail,"detail-grid").textContent,/尚不能证明请求发出/);
  assert.match(findClass(f.detail,"execution-history").textContent,/完成核验前的提交观察.*最终结论以当前业务核验结果为准/);
  assert.match(findClass(f.detail,"application-card-copy").textContent,/已取得本次业务操作的完成核验证据/);
});

test("actual execution stages show durable total and stage elapsed time, while completion retires the timer", async () => {
  const {executionWaitMessage}=await import("../agentbridge/workspace/static/workspace_results.mjs");
  const started=Date.parse("2026-10-23T12:00:00Z"),f=fixture();
  const r=result(1,"running",[]);
  r.businessExecution={schemaVersion:"agentbridge.business-execution.v1",phase:"verifying_result",actualPhase:"verifying_result",
    operationId:"commit-current",operationStartedAt:new Date(started).toISOString(),
    phaseStartedAt:new Date(started+5000).toISOString(),phaseObservedAt:new Date(started+5000).toISOString()};
  assert.match(executionWaitMessage(r,started+12000),/本次执行已等待 12 秒.*当前阶段 7 秒.*可以离开此页/);
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.match(findClass(f.detail,"detail-grid").textContent,/核对 OA 结果/);
  assert.doesNotMatch(f.detail.textContent,/请求已发出|已完成|%/);
  for(const status of ["succeeded","failed","outcome_unknown","canceled"]) {
    r.task={...r.task,status,version:r.task.version+1};
    r.businessExecution={...r.businessExecution,phase:status==="succeeded"?"verified":status==="outcome_unknown"?"outcome_unknown":"failed"};
    assert.equal(executionWaitMessage(r,started+24000),"");f.renderTaskDetail(r);
    assert.equal(findClass(f.detail,"business-wait").hidden,true);
  }
});

test('scoped remaining query summary overrides a full OA read count in both card and detail',()=>{
 const f=fixture(),r=result(1,'succeeded',[]);
 r.task.title='查询OA待办';r.task.summary={message:'本次查询返回 14 项'};
 r.actionableResults=[{sourceTaskId:'source',operationId:'op',remaining:{requestedCount:4,matchedCount:2,missingCount:1,changedCount:1},targets:[
  {targetKey:'one',title:'剩余一',enabled:true},{targetKey:'two',title:'剩余二',enabled:true}]}];
 f.upsertTaskCard(r);f.renderTaskDetail(r);
 const copy=findClass(f.chat,'application-card-copy');
 assert.match(f.chat.textContent,/原批次剩余事项查询/);
 assert.match(copy.textContent,/剩余 4 项.*仍匹配 2 项.*未找到 1 项.*资格变化 1 项/);
 assert.doesNotMatch(copy.textContent,/返回 14/);assert.doesNotMatch(f.detail.textContent,/返回 14/);
 assert.match(f.detail.textContent,/未找到不代表已成功/);
});

test('credential failure replaces indefinite query progress and clears on recovery', () => {
  const f=fixture(), r=result(1,'active',[]);
  r.task.summary={preparation:{kind:'oa_pending_query',state:'pending'}};
  r.preparationHealth={state:'authentication_required',label:'连接认证失败',message:'请联系管理员检查连接凭证。原请求已保留。'};
  f.upsertTaskCard(r);f.renderTaskDetail(r);
  assert.match(f.chat.textContent,/连接认证失败/);
  assert.match(f.detail.textContent,/连接认证失败/);
  assert.doesNotMatch(f.chat.textContent,/正在查询最新/);
  r.preparationHealth=null;r.task.status='succeeded';r.task.version++;
  f.upsertTaskCard(r);
  assert.doesNotMatch(f.chat.textContent,/连接认证失败/);
});


test('load feedback stays on the original use record and restores the saved receipt', async () => {
  const calls = [], receipt = {status:'recorded',feedback_id:'saved',rating:'incorrect',comment:'不要补效果。',version:'1.0.0',profile:'use'};
  const f = fixture({makeFeedbackRequestKey: () => 'load-feedback-key', submitSkillFeedback: async (...args) => {calls.push(args);return {feedback:{available:false,receipt}};}});
  const event = {event_id:'original',name:'周报助手',status:'succeeded',version:'1.0.0',profile:'use',feedback:{available:true,receipt:null}};
  const card = f.renderSkillCard(event), view = feedbackNodes(card);
  assert.match(card.textContent,/评价这次使用/);
  choose(view,'incorrect');comment(view,'不要补效果。');await submit(view);
  assert.equal(calls[0][0],'original');
  assert.deepEqual(Object.keys(calls[0][1]).sort(),['comment','rating','requestKey']);
  assert.equal(view.form.hidden,true);
  const restored = f.renderSkillCard({...event,feedback:{available:false,receipt}});
  assert.match(feedbackNodes(restored).receipt.textContent,/不要补效果/);
  const legacy = f.renderSkillCard({...event,event_id:'legacy',feedback:{available:false,receipt:null}});
  assert.equal(feedbackNodes(legacy).panel.hidden,true);
});

test("OA login cards keep one usable login action in chat and detail, and retire it on expiry", () => {
  const f = fixture({restartOaLogin:async () => {}});
  const login = {...interaction("oa-login", "credential"), display:{systemId:"oa"}};
  const pending = result(1, "waiting_user", [login]);
  pending.task.current_interaction_id = login.interactionId;
  f.upsertTaskCard(pending);
  f.renderTaskDetail(pending);
  const card = f.state.taskCards.get("task:summary");
  for (const view of [card, f.detail]) {
    assert.match(view.textContent, /等待你操作/);
    assert.equal(links(view).filter(link => link.textContent === "打开 OA 登录页").length, 1);
  }
  const expired = result(2, "expired", [{...login, state:"expired", presentation:{}}]);
  expired.task.current_interaction_id = login.interactionId;
  expired.expiredOaLoginInstance = "test-instance";
  f.upsertTaskCard(expired);
  f.renderTaskDetail(expired);
  for (const view of [card, f.detail]) {
    assert.match(view.textContent, /登录卡已过期/);
    assert.equal(links(view).filter(link => link.textContent === "打开 OA 登录页").length, 0);
    assert.equal(descendants(view).filter(node => node.tag === "button" && !node.hidden && node.textContent === "重新登录 OA").length, 1);
  }
});

test("batch summary and detail display the same stopped-item breakdown only for the bound batch", () => {
  for (const [state, label] of [["expired","已过期"], ["canceled","已取消"]]) {
    const f = fixture(), r = result(1, "partially_succeeded", []);
    const counts = `已核验成功 1 项，${label} 1 项，失败 0 项，结果未知 0 项，未开始 2 项`;
    const summary = {batchId:"original", state:"partially_succeeded", currentOrdinal:2, totalCount:4,
      succeededCount:1, failedCount:1, currentItem:{ordinal:2,state}};
    r.task.summary = {batch: summary};
    r.batch = {...summary, outcomeText:counts, items:["succeeded",state,"queued","queued"]
      .map((state,index)=>({state,ordinal:index+1,itemId:String(index)}))};
    f.upsertTaskCard(r);
    f.renderTaskDetail(r);
    for (const view of [f.chat, f.detail]) {
      assert.ok(view.textContent.includes(counts));
      assert.doesNotMatch(view.textContent, /失败 1 [项条]|全部完成/);
      assert.equal(links(view).length, 0);
    }
    r.batch.batchId = "different";
    r.batch.outcomeText = "不应采用的其他批次汇总";
    f.renderTaskDetail(r);
    assert.doesNotMatch(f.detail.textContent,/其他批次汇总/);
  }
});

function workLogExample(phase = "expired") {
  const r = result(1, phase === "preview" ? "succeeded" : "expired", []);
  r.task.title = "工作日志";
  r.workLogComparison = {readOnly: true, status:"unchecked", date:"2026-08-30", revision:"original",
    profile:phase === "preview" ? "preview" : "fill", expired:phase === "expired"};
  return r;
}
function checkResponse(status = "similar") {
  const items = status === "empty" ? [] :
    [{content:"<img onerror=private>合成库存盘点", hours:2, project:"合成项目", differences:["正文不同","工时不同"],
      similar:status === "similar"}];
  return {readOnly:true, date:"2026-08-30", revision:"original", status, count:items.length, items,
    checkedAt:"2026-08-30T17:10:20Z", original:{content:"盘点", hours:1}};
}
const checkButton = root => descendants(root).find(node => node.tag === "button" && /核对当天已有日志/.test(node.textContent));

test("an original date comparison stays private, tells an expired form from a failed write and is click-only", async () => {
  const calls = [];
  let finish;
  const f = fixture({continueTask:assert.fail, compareWorkLog:(...args) => {
    calls.push(args); return new Promise(resolve => {finish = resolve;});
  }});
  const r = workLogExample();
  f.upsertTaskCard(r);
  f.renderTaskDetail(r);
  for (const surface of [f.detail, f.chat]) {
    assert.match(surface.textContent, /填写卡已过期，本卡未提交。请先核对原日期/);
    assert.doesNotMatch(surface.textContent, /请重新发起|整批重试/);
  }
  assert.match(f.detail.textContent, /2026-08-30 · 泰华本人日志.*未包含个人修改.*尚未查询/s);
  assert.equal(checkButton(f.chat), undefined);
  assert.equal(calls.length, 0);
  const button = checkButton(f.detail);
  const pending = button.events.click();
  f.renderTaskDetail(r);
  assert.equal(checkButton(f.detail), button);
  assert.equal(button.disabled, true);
  await button.events.click();
  assert.deepEqual(calls, [["task", "original", undefined]]);
  finish(checkResponse()); await pending;
  assert.match(f.detail.textContent, /1 条内容相似，相似不代表重复.*核对时间（北京）.*01:10:20.*原草稿.*合成库存盘点.*工时不同/s);
  assert.doesNotMatch(f.chat.textContent, /合成库存盘点/);
  assert.equal(descendants(f.detail).some(node => node.tag === "img"), false);
  assert.equal(links(f.detail).length, 0);
  const recheck = button.events.click();
  assert.doesNotMatch(f.detail.textContent, /合成库存盘点/);
  finish(checkResponse("empty")); await recheck;
  assert.match(f.detail.textContent, /已查完，当天没有本人日志/);
  assert.equal(calls.length, 2);
});

test("a checked date is never shown after a task switch, stale reply, lost grant or session switch", async () => {
  const {createLifecycle} = await import("../agentbridge/workspace/static/workspace_lifecycle.mjs");
  let scope = createLifecycle().scope();
  let finish;
  const f = fixture({getViewScope:() => scope, compareWorkLog:() => new Promise(resolve => {finish = resolve;})});
  const r = workLogExample("preview");
  f.renderTaskDetail(r);
  const request = checkButton(f.detail).events.click();
  const other = result(3, "expired", []);
  other.task.task_id = "different";
  f.renderTaskDetail(other);
  finish(checkResponse()); await request;
  assert.doesNotMatch(f.detail.textContent, /合成库存盘点|本卡未提交|请重新发起/);
  assert.match(f.detail.textContent, /先核对办理记录/);
  f.renderTaskDetail(r);
  const again = checkButton(f.detail).events.click();
  finish(checkResponse("partial")); await again;
  assert.match(f.detail.textContent, /未读全.*合成库存盘点/s);
  scope.dispose();
  assert.doesNotMatch(f.detail.textContent, /合成库存盘点/);
  scope = createLifecycle().scope();
  const denied = checkButton(f.detail).events.click();
  finish({readOnly:true, status:"forbidden"}); await denied;
  assert.match(f.detail.textContent, /当前无权核对/);
  assert.equal(checkButton(f.detail).disabled, true);
  r.workLogComparison = {status:"forbidden", readOnly:true};
  f.renderTaskDetail(r);
  assert.equal(checkButton(f.detail), undefined);
  assert.match(f.detail.textContent, /查询权限/);
});

test("an uncertain read, wrong date, or unavailable data cannot stand for an empty day, and no automatic retry", async () => {
  let calls = 0;
  const f = fixture({compareWorkLog:async () => {
    if (++calls === 1) throw new Error("合成私有错误");
    if (calls === 2) return {...checkResponse(), date:"2026-08-29"};
    return checkResponse("other");
  }});
  f.renderTaskDetail(workLogExample("preview"));
  for (let i=1; i<=2; i++) {
    await checkButton(f.detail).events.click();
    assert.equal(calls, i);
    assert.match(f.detail.textContent, /本次未能核实/);
    assert.doesNotMatch(f.detail.textContent, /私有错误|合成库存盘点|没有本人日志/);
  }
  await checkButton(f.detail).events.click();
  assert.match(f.detail.textContent, /已有 1 条。未发现相似项/);
});

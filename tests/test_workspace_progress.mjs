import test from "node:test";
import assert from "node:assert/strict";
import { createChatProgress } from "../agentbridge/workspace/static/workspace_progress.mjs";
import { createResultView } from "../agentbridge/workspace/static/workspace_results.mjs";
import { createChatStream } from "../agentbridge/workspace/static/workspace_stream.mjs";
import { createLifecycle } from "../agentbridge/workspace/static/workspace_lifecycle.mjs";
import { replyHostLabel } from "../agentbridge/workspace/static/workspace_hosts.mjs";

class Element {
  children = [];
  attributes = {};
  className = "";
  textContent = "";
  isConnected = true;
  open = false;
  classList = { remove: () => {} };
  append(...children) { this.children.push(...children); }
  prepend(child) { this.children.unshift(child); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  get lastElementChild() { return this.children.at(-1); }
}

function fixture() {
  const root = new Element();
  const state = { liveMessages: new Map() };
  let scrolls = 0;
  const document = { createElement: () => new Element() };
  const { renderMarkdown } = createResultView({ document });
  const api = createChatProgress({ state, document, renderMarkdown,
    $: () => root, scrollChat: () => scrolls++, scheduleChatRefresh: () => {},
    attachDispatchCancel: () => { throw Error("accepted dispatch must not be canceled as unsent"); },
  });
  return { ...api, state, root, scrolls: () => scrolls };
}

test("streamed and recovered replies identify their own dispatch, independent of the new default", () => {
  const f = fixture();
  f.state.hostChoices = {default_instance_id:"pi1"};
  const live = f.ensureLiveMessage("local");
  assert.equal(live.hostLabel.hidden,true);
  f.adoptLiveMessage("local","actual","question");
  f.handleChatProgress({runId:"actual",hostType:"openclaw",instanceId:"openclaw-default",label:"已接收"});
  assert.equal(live.hostLabel.textContent,"OpenClaw");
  assert.equal(live.hostLabel.hidden,false);
  f.handleChatDelta({runId:"actual",state:"final",text:"Pi"});
  assert.equal(live.hostLabel.textContent,"OpenClaw");
  assert.equal(live.hostLabel.title,"OpenClaw · openclaw-default");
  f.restoreActiveDispatches([{runId:"resumed",state:"accepted",hostType:"nanobot",instanceId:"nb1"}]);
  assert.equal(f.state.liveMessages.get("resumed").hostLabel.textContent,"NanoBot");
  const document = {createElement:()=>new Element()};
  assert.equal(replyHostLabel(document,{host:{display_name:"Pi",instance_id:"pi1"}}).textContent,"Pi");
  assert.equal(replyHostLabel(document,{}).textContent,"宿主未记录");
});

test("cumulative preambles replace one collapsed description without scrolling per fragment", () => {
  const f = fixture();
  const text = "已定位到工作交接单，事项 ID 是 123456789。现在打开审批核对卡。";
  f.handleChatProgress({ runId: "run", kind: "preamble", text: text[0] });
  const before = f.scrolls();
  for (let i = 2; i <= text.length; i++) {
    f.handleChatProgress({ runId: "run", kind: "preamble", text: text.slice(0, i) });
  }
  const live = f.state.liveMessages.get("run");
  assert.equal(f.root.children.length, 1);
  assert.equal(live.progress.children.length, 2);
  assert.equal(live.progress.children[0], live.progressRow);
  assert.equal(live.progressDetails.open, false);
  assert.equal(live.progressDescription.textContent, text);
  assert.equal(live.progressRow.lastElementChild.textContent, "正在梳理处理步骤");
  assert.equal(f.scrolls(), before);
  live.progressDetails.open = true;
  f.handleChatProgress({ runId: "run", kind: "preamble", text: "下一步说明" });
  assert.equal(live.progressDetails.open, true);
  assert.equal(live.progressDescription.textContent, "下一步说明");
});

test("tool, lifecycle and failure update one accessible status and preserve actions", () => {
  const f = fixture();
  f.addLiveProgress("run", "正在连接智能体", "active");
  const live = f.state.liveMessages.get("run");
  const row = live.progressRow;
  const cancel = new Element();
  live.actions.append(cancel);
  for (const phase of ["start", "update", "result"]) {
    f.handleChatProgress({ runId: "run", kind: "tool", phase, label: "正在调用 OA 能力" });
  }
  assert.equal(live.progressRow, row);
  assert.equal(live.progress.children.length, 1);
  assert.equal(row.attributes.role, "status");
  f.handleChatProgress({ runId: "run", kind: "lifecycle", phase: "end", label: "智能体处理完成" });
  assert.equal(row.lastElementChild.textContent, "正在整理处理结果");
  f.addLiveProgress("run", "处理未完成", "failed");
  assert.equal(row.className, "live-progress-row failed");
  assert.equal(live.actions.children[0], cancel);
});

test("dispatch adoption, concurrent runs and final cleanup keep separate ownership", () => {
  const f = fixture();
  f.addLiveProgress("dispatch", "正在连接智能体", "active");
  const live = f.adoptLiveMessage("dispatch", "run", "处理请求");
  f.handleChatProgress({ runId: "run", kind: "preamble", text: "第一条说明" });
  f.handleChatProgress({ runId: "other", kind: "preamble", text: "另一条说明" });
  assert.equal(f.state.liveMessages.has("dispatch"), false);
  f.handleChatDelta({ runId: "run", state: "final", text: "请核对审批卡" });
  assert.equal(live.progress.children.length, 0);
  assert.equal(live.text.textContent, "请核对审批卡");
  assert.equal(f.state.liveMessages.has("run"), false);
  assert.equal(f.state.liveMessages.get("other").progressDescription.textContent, "另一条说明");
});

test("trial result says saved only with the server's reported receipt, independently of model prose", () => {
  for (const [receipt, saved] of [[{status: "reported", test_id: "test"}, true], [{status: "reported"}, false], [{status: "not_reported", test_id: "test"}, false], [null, false]]) {
    const f = fixture();
    const live = f.ensureLiveMessage("run");
    live.requestSkillTrial = {draft_id: "draft", expected_revision: 7, profile: "preview", name: "周报助手"};
    f.handleChatDelta({runId: "run", state: "final", text: "模型说已保存",
      ...(receipt ? {skillTrial: {...live.requestSkillTrial, ...receipt, revision: 7}} : {})});
    assert.match(live.trialStatus.textContent, /修订 7.*草稿预览/);
    assert.equal(live.trialStatus.textContent.includes("样例已保存，待人工复核"), saved);
    assert.equal(live.text.textContent, "模型说已保存");
  }
});


test("protected CSV cards accept only the exact authenticated same-origin route", () => {
  const { appendArtifactList: render } = createResultView({
    document: { createElement: () => new Element() },
  });
  for (const [url, allowed] of [["/api/database/reports/taihua_primary/" + "a".repeat(32) + "/download", true],
                               ["/api/analytics/reports/" + "a".repeat(32) + "/download", false],
                               ["//attacker.test/file", false], ["/api/other/file", false]]) {
    const root = new Element();
    render(root, [{state: "ready", filename: "daily.csv", artifact_type: "database_csv",
                   download_url: url, byte_size: 10, expires_at: "2099"}]);
    const row = root.children[0].children[1];
    assert.equal(row.children.some(child => child.className === "secondary task-artifact-download"), allowed);
  }
});


test("an explicit no-retry terminal event stays non-retryable without tool progress", async () => {
  for (const safe of [false, true]) {
    let renderedRetry;
    const scope = createLifecycle().scope();
    const { consumeChatStream: consume } = createChatStream({
      state: { activeStreams: new Map() }, getScope: () => scope,
      fetchChatStreamResponse: async () => ({ok: true, body: {getReader: () => ({
        read: async () => ({value: new TextEncoder().encode(
          `event: chat\ndata: ${JSON.stringify({state: "error", text: "结果未确认", safeToRetry: safe})}\n\n`
        ), done: false}),
        cancel: async () => {},
      })}}),
      agentFailureMessage: text => text,
      renderRunFailure: (_id, _text, retry) => { renderedRetry = retry; },
    });
    await assert.rejects(consume({message: "do not replay", idempotencyKey: "run"}));
    assert.equal(renderedRetry, safe);
    scope.dispose();
  }
});

test("generic OpenClaw thinking heartbeat does not overwrite central step progress", () => {
  const f = fixture();
  f.handleChatProgress({ runId: "r1", kind: "phase", phase: "thinking", label: "正在核验与思考" });
  const row = f.state.liveMessages.get("r1").progressRow;
  f.state.liveMessages.get("r1").startedAt -= 3000;
  assert.equal(row.lastElementChild.textContent, "正在核验与思考");
  f.handleChatProgress({ runId: "r1", kind: "tool", phase: "tool", label: "第 1 步：正在查询 OA 已办…" });
  assert.equal(f.state.liveMessages.get("r1").elapsed.textContent, "已用 3 秒");
  assert.equal(row.lastElementChild.textContent, "第 1 步：正在查询 OA 已办…");
  f.handleChatProgress({ runId: "r1", kind: "phase", phase: "thinking", label: "正在核验与思考" });
  assert.equal(row.lastElementChild.textContent, "第 1 步：正在查询 OA 已办…");
  f.handleChatProgress({ runId: "r1", kind: "phase", phase: "generating", label: "第 1 步完成，正在整理分析…" });
  assert.equal(row.lastElementChild.textContent, "第 1 步完成，正在整理分析…");
  f.handleChatProgress({ runId: "r1", kind: "phase", phase: "thinking", label: "正在核验与思考" });
  assert.equal(row.lastElementChild.textContent, "第 1 步完成，正在整理分析…");
  f.handleChatProgress({ runId: "r1", kind: "lifecycle", phase: "end", label: "智能体处理完成" });
  assert.equal(row.lastElementChild.textContent, "正在整理处理结果");
});

test("refresh restores accepted result recovery without offering resend or cancel", () => {
  const f = fixture();
  const restore = f.restoreActiveDispatches;
  restore([{dispatchId: "d", runId: "r", state: "accepted", lastErrorCode: "HOST_RUN_RESULT_PENDING"}]);
  assert.equal(f.state.liveMessages.get("r").progressRow.lastElementChild.textContent, "请求已接收，正在恢复结果；不会重复执行");
  assert.equal(f.state.liveMessages.get("r").actions.children.length, 0);
});

test("a second trusted card replaces the original action and closure removes it", () => {
  const f = fixture();
  const dispatchId = "6eca74aa-a051-45bb-a43a-c1552870c543";
  const event = {runId: "sample", dispatchId, kind: "private_interaction", status: "waiting_private"};
  f.handleChatProgress({...event, cardRevision: 1});
  const live = f.state.liveMessages.get("sample");
  const first = live.actions.children[0];
  assert.equal(first.href, `/api/chat/dispatches/${dispatchId}/private-card?revision=1`);
  f.handleChatProgress({...event, cardRevision: 2});
  assert.equal(live.actions.children.length, 1);
  assert.equal(live.actions.children[0].href, `/api/chat/dispatches/${dispatchId}/private-card?revision=2`);
  f.handleChatProgress({...event, status: "closed", cardRevision: 2});
  assert.equal(live.actions.children.length, 0);
});

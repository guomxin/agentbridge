import { createDirectory } from "./workspace_directory.mjs";
import { reconcileChildren } from "./workspace_dom.mjs";
import { profileLabel } from "./workspace_skills.mjs";
import { statusLabel, trustedInteractionUrl } from "./workspace_results.mjs";
import { hostName } from "./workspace_hosts.mjs";

import { sharedFiles } from "./workspace_shared_files.mjs";
import { createMemory } from "./workspace_memory.mjs";
import { createTurnContext } from "./workspace_turn_context.mjs";

export function conversationSelection(conversation, context = conversation?.context) {
  if (conversation?.create) return {conversation:{create:conversation.create,revision:conversation.revision}};
  const preferenceRevision = conversation?.conversations?.find(c=>c.id===conversation.activeId)?.preferenceRevision;
  return conversation?.revision > 0
    ? {conversation: {id: conversation.activeId, revision: conversation.revision,
      ...(preferenceRevision ? {preferenceRevision} : {}),
      ...(conversation.capabilities?.unified ? {epoch:conversation.epoch} : {}), ...(context ? {context} : {})}}
    : {};
}

// Codes are references from the authorized conversation projection. Never infer
// a task from Markdown, a copied number, or the current host's private history.
function validTaskRef(task) {
  return task && typeof task.taskId === "string" && task.taskId &&
    typeof task.code === "string" && /^[A-F0-9]{8}$/i.test(task.code) ? task : null;
}

function taskOf(message) {
  return message.role === "assistant" ? validTaskRef(message.task) : null;
}

function tasksOf(message) {
  if (message.role !== "assistant") return [];
  const found = [];
  const primary = validTaskRef(message.task);
  if (primary) found.push(primary);
  for (const item of message.items || []) {
    const nested = validTaskRef(item?.task);
    if (nested) found.push(nested);
  }
  return found;
}

export function publicCommand(text) {
  return text.replace(/^(办理|同步)(?:清单 [0-9a-f]{8}|候选 [0-9a-f]{16}) (第 [0-9、]+ 项待办)$/,"$1$2")
    .replace(/^((?:查看|恢复|继续|取消)原任务) [A-Fa-f0-9]{8}$/, "$1");
}

const resumable = status => ["active", "running", "waiting_user"].includes(status);

export function linkedTask(conversation, taskId) {
  if (!conversation?.activeId) return null;
  for (let i = (conversation.messages?.length || 0) - 1; i >= 0; i--) {
    const match = tasksOf(conversation.messages[i]).find(t => t.taskId === taskId);
    if (match) return match;
  }
  return null;
}

export function canContinueSharedTask(conversation, task) {
  const linked = linkedTask(conversation, task.task_id);
  return resumable(task.status) && resumable(linked?.status) &&
    (!linked.card || linked.card.action === "continue");
}

// The stored reply describes the original instant. Only the live card should
// supply the current batch position or suggest an action on a later item.
function cardMessage(message, task) {
  if (!task?.card) return message;
  if (!resumable(task.status)) {
    if (task.kind === "login") return {...message, text:task.card.label};
    if (task.kind === "batch" && message.text.startsWith("已为所选 "))
      return {...message, text:"本批次办理结果见下方记录。"};
  }
  const first = message.text.match(/^已为所选 (\d+) 项 OA 待办发起核对，尚未提交。/);
  if (first) return {...message, text:"已选 " + first[1] + " 项 OA 待办。" +
    (task.kind === "batch" ? "请逐项核对，每次确认只提交当前一项。" : "")};
  return message;
}

function preferenceLabel({skillChoice:choice, skillName, skillMode, sourceName, skillInvalid}) {
  if (skillInvalid || choice?.unavailable) return "默认助手不可用，请重新选择或恢复自动匹配";
  if (!choice) return "自动匹配";
  if (choice.disabled) return "已关闭自动匹配";
  return [skillName || choice.skill_id, choice.version, profileLabel(choice.profile, skillMode), sourceName || choice.source_id].filter(Boolean).join(" · ");
}

export function syncComposerGuard(state, form, {saving = false} = {}) {
  if (!form) return;
  const locked = Boolean(saving || state.conversationBlocked || state.hostChanging || state.conversationSwitching);
  form.inert = locked;
  if (form.dataset) {
    if (state.hostChanging || state.conversationSwitching || saving) form.dataset.switching = "1";
    else delete form.dataset.switching;
  }
  const sendButton = form.querySelector?.(".send-button");
  if (sendButton) {
    const busy = locked || Boolean(state.hostBlocked || state.turnNeedsReview || form.elements?.message?.disabled);
    sendButton.disabled = busy;
    sendButton.setAttribute?.("aria-busy", state.hostChanging || state.conversationSwitching || saving ? "true" : "false");
    sendButton.title = state.hostChanging ? "正在切换宿主，请稍候…" :
      state.conversationSwitching ? "正在切换会话…" : saving ? "正在保存会话设置…" :
      state.conversationBlocked ? "会话状态尚未确认，请刷新后再发送。" :
      state.hostBlocked ? "当前宿主不可用或未加入此会话。" :
      state.turnNeedsReview ? "原文或事项已变化，请先重新选择。" : "";
  }
}

export function createConversations({document, $, state, api, getScope, reload, messageElement,
  switchView, loadTaskDetail, executeChatMessage,
  scrollChat, saveReading, restoreReading, toast, restoreComposer, resetComposer, refreshPicker, resetChat, alignHost, syncComposer, syncSkillSources, appendSkillFeedback, confirm = message => globalThis.confirm(message)}) {
  const panel = $("#conversation-panel");
  const status = $("#conversation-status");
  const title = $("#conversation-title");
  const open = $("#conversation-open");
  const create = $("#conversation-create");
  const notice = $("#conversation-notice");
  const sendError = $("#conversation-error");
  const chat = $("#chat-messages");
  const path = "/api/conversations";
  const memory = createMemory({document,$,state,api,getScope,refresh});
  const itemRefs = new WeakMap();
  const turn = createTurnContext({state, document, $, getScope, api, toast, executeChatMessage,
    resetComposer, appendItems, renderedItems});
  const directory=createDirectory({document,$,state,api,getScope,turn,toast,applySelection,switchView,restoreComposer,resetComposer,request,sync,change,refresh,confirm});
  const nodes = new Map();
  const feedback = new Map();
  let emptySummary = null;
  function releaseNode(key) {
    feedback.get(key)?.();
    feedback.delete(key);
    nodes.delete(key);
  }
  function clearNodes() {
    emptySummary = null;
    for (const key of nodes.keys()) releaseNode(key);
  }
  let inputs = [];
  let saving = false, polling = false;
  // The foreground and every connected tab can announce the same decision.
  // A background read must not abort the read acquiring its signed receipt.
  let receiptReads = 0;
  // Per-tab suppression only. Central checks the exact result versions across tabs.
  const handledReads = new Set();
  const selected = () => state.conversation?.conversations.find(item => item.id === state.conversation.activeId);
  // Repainting a row (including a sibling's progress) must not unlock an
  // in-flight or uncertain decision. Proofs can rotate for the same action.
  const decisionLocks = new Set();
  const retryOnRefresh = new Set();
  const decisionKey = (ticket, item) => JSON.stringify([
    state.conversation.activeId, selected()?.epoch, ticket, item.actionId, item.revision
  ]);
  const currentWeb = () => state.conversation?.endpoints.find(endpoint =>
    endpoint.channel === "web" && endpoint.instanceId === state.hostChoices?.default_instance_id);

  async function request(scope, body) {
    if (state.conversation?.capabilities?.unified && ["select","create","clear","close"].includes(body?.action)) {
      const target=state.conversation.conversations.find(c=>c.id===body.conversationId);
      body={...body,requestKey:crypto.randomUUID(),...(target ? {epoch:body.epoch??target.epoch} : {})};
    }
    if (body && body.action!=="page") body={...body,expectedRevision:state.conversation?.revision};
    const result = await api(path, {scope, timeoutMs:15000,
      ...(body ? {method:"POST", csrf:true, body} : {})});
    scope.assertCurrent();
    if (!Number.isSafeInteger(result?.revision) || !Array.isArray(result.endpoints)
        || !Array.isArray(result.messages) || !Array.isArray(result.conversations)
        || (result.activeId !== null && !result.conversations.some(item => item.id === result.activeId))) {
      throw new Error("会话状态不完整");
    }
    if (state.conversation?.capabilities?.unified && !result.capabilities?.unified)
      throw new Error("会话协议已变化，请更新工作台。");
    // A host can register during its first legacy reply. The next read then
    // advertises unified support without a selection. Negotiate on this same
    // page before adopting the view or asking for the directory.
    if (!body && state.webPage && !state.conversation?.capabilities?.unified &&
        result.capabilities?.pages && result.capabilities.unified && !result.access) {
      const upgraded = await request(scope,{action:"page",webPage:state.webPage,headProtocol:1});
      if (!upgraded.capabilities?.unified || !upgraded.access) throw new Error("会话协议尚未就绪");
      return upgraded;
    }
    return directory && (!body || body.action==="page") ? directory.decorate(result) : result;
  }

  function clearSendError() {
    sendError.hidden = true;
    sendError.textContent = "";
  }

  function failSend(key, message, error, reason, confirmedItem) {
    // A rejected or uncertain request must not look like saved history.
    state.localMessages.delete(key);
    state.liveMessages.delete(error.runId || key);
    if (confirmedItem) {
      // A stop can land on either side of the one-time read. Until the next
      // authoritative view, hide this offer without changing its signed receipt.
      const [id, revision] = confirmedItem;
      const messages = state.conversation.messages.map(m => !m.items ? m : {
        ...m, items: m.items.map(i => i.actionId === id && i.revision === revision
          ? {...i, canSummarize:false} : i),
      });
      state.conversation = {...state.conversation, messages};
    }
    render();
    const input = $("#chat-form textarea[name='message']");
    if (!input.value && publicCommand(message) === message && error?.details?.hadToolActivity !== true) {
      input.value = message;
    }
    if (error.code === "INVALID_REQUEST") reason = "请核对助手版本、模式和数据源，并检查消息长度及敏感信息。";
    if (!reason || error instanceof TypeError || error.code === "WORKSPACE_STREAM_INCOMPLETE") {
      reason = "未能确认发送结果，请先刷新对话核对。系统不会自动重发。";
    }
    sendError.textContent = reason;
    sendError.hidden = false;
    if (confirmedItem || error.code === "AGENT_RUN_FAILED" || error.code === "AGENT_RUN_ABORTED")
      return refresh({reconcile:true});
  }

  function reset() {
    clearDeferredSelection();
    directory?.reset();
    memory.reset();
    if (state.refreshingWorkspace) turn.suspend();
    else {
      turn.reset();
      closeHeadChannel();
    }
    if (panel.open) panel.close();
    panel.inert = false;
    saving = false;
    inputs = [];
    title.value = "";
    clearNodes();
    clearSendError();
    $("#conversation-list").replaceChildren();
    $("#conversation-endpoints").replaceChildren();
    state.conversation = null;
    state.conversationBlocked = true;
    state.sharedHistoryLoaded = false;
    notice.hidden = open.hidden = true;
    notice.textContent = status.textContent = "";
    $("#chat-title").textContent = "与智能体协作";
    $("#chat-title").title = "";
  }

  // Host choices can settle after the conversation has already rendered.
  // Keep this label in sync with the confirmed selection, without rebuilding the timeline.
  function syncEmptySummary(active) {
    if (!emptySummary) return;
    const choices = state.hostChoices;
    const host = choices?.items?.find(item => item.instance_id === choices.default_instance_id)?.display_name;
    const hasTg = state.conversation.endpoints?.some(e => e.channel === "telegram" && active?.endpointIds?.includes(e.id));
    const text = [host && "当前宿主：" + host, hasTg ? "已接入本人 Telegram 入口" : "仅当前网页入口可见"].filter(Boolean).join(" · ");
    if (emptySummary.textContent !== text) emptySummary.textContent = text;
  }

  function sync({refreshDirectory = false} = {}) {
    openHeadChannel();
    const active = selected();
    const web = currentWeb();
    const member = active?.endpointIds.includes(web?.id);
    // Unavailable entries are excluded from the directory. Keep their exit path.
    open.hidden = Boolean(directory && state.conversation?.capabilities?.directory && (state.conversation.capabilities.unified || active?.available!==false))
      || (!state.conversation?.conversations.length && !state.conversation?.endpoints.some(e => e.channel === "web"));
    open.disabled = Boolean(saving || state.hostChanging || state.conversationSwitching || state.conversationBlocked);
    memory.sync();
    syncComposer?.();
    syncSkillSources?.();
    directory?.update({force:refreshDirectory});
    const heading = $("#chat-title");
    heading.textContent = active?.title || "与智能体协作";
    heading.title = active?.title || "";
    // The selector is inside the composer: an unusable route must not
    // prevent choosing a valid one. Keep the draft editable in that case.
    const form = $("#chat-form");
    state.hostBlocked = Boolean((state.conversation?.capabilities?.unified && !active) || !state.hostChoices?.default_instance_id || state.hostChoices.default_unavailable ||
      (active && (!member || !active.available)));
    syncComposerGuard(state, form, {saving});
    const sendButton = $("#chat-form .send-button");
    if (sendButton && sendButton !== form?.querySelector?.(".send-button")) {
      sendButton.disabled = Boolean(form.inert || state.hostBlocked || state.turnNeedsReview || form.elements?.message?.disabled);
      sendButton.setAttribute?.("aria-busy", state.hostChanging || state.conversationSwitching || saving ? "true" : "false");
    }
    if (state.conversationBlocked) return;
    if (state.conversation?.capabilities?.unified) {
      syncEmptySummary(active);
      const access=state.conversation.access;
      const isWarn=access==="choose" || access==="unavailable" || active?.available===false || (active && !member);
      const warning=access==="choose" ? "升级前各端的话题不同。请选择一个会话，或新建对话，之后各端会自动跟随。" :
        access==="unavailable" || active?.available===false ? "当前话题在此入口不可用，请选择有权访问的会话或新建对话。" :
        active && !member ? "当前宿主未加入此会话，请切换到有权访问的宿主。" :
        state.hostChanging ? "正在切换宿主，请稍候…" :
        active?.skillChoice ? "会话默认 · "+preferenceLabel(active) : "";
      notice.hidden=!warning;
      notice.textContent=warning;
      if (notice.dataset) {
        if (warning) notice.dataset.tone=isWarn ? "warn" : "info";
        else delete notice.dataset.tone;
      }
      return;
    }
    if (state.conversation?.create) {
      notice.hidden=false;
      const saved=state.conversation.defaultScope;
      const {create,endpoints}=state.conversation;
      const members=endpoints.filter(e=>create.endpointIds?.includes(e.id));
      const mode=create.template && saved ? saved.mode : "off";
      const delivery=members.some(e=>e.channel==="telegram") ?
        " · "+({off:"TG 同步关闭",results:"TG 仅回复",all:"TG 提问和回复"})[mode] : "";
      notice.textContent=members.length ? "新对话 · "+members.map(e=>e.label).join("、")+delivery :
        "首条发送时创建，仅当前网页宿主可见。";
      open.disabled=true;
      return;
    }
    notice.hidden = !active && open.hidden && !state.conversation?.revision;
    if (active?.available === false) notice.textContent = "有成员已失效，历史与发送已暂停。请选择其他话题。";
    else if (active && !member) notice.textContent = "当前宿主未加入此会话。请切换到已加入的宿主。";
    else notice.textContent = active
      ? "可跨端续办 OA 和工作日志。会话默认 · " + preferenceLabel(active)
      : "请先选择会话。";
  }

  function block(message) {
    if (panel.open) panel.close();
    state.conversationBlocked = true;
    directory?.reset();
    memory.reset();
    turn.suspend();
    clearSendError();
    sync();
    chat.replaceChildren();
    clearNodes();
    notice.hidden = false;
    notice.textContent = message;
  }

  async function load(scope) {
    try {
      let result = await request(scope);
      if (!state.webPage && result.capabilities?.pages && directory) {
        const webPage = crypto.randomUUID();
        result = await request(scope,{action:"page", webPage, ...(result.capabilities.unified ? {headProtocol:1} : {})});
        scope.assertCurrent();
        state.webPage = webPage;
      }
      scope.assertCurrent();
      if (result.capabilities?.unified && turn.leaving(result) && directory && state.conversation) {
        follow(result);
        return;
      }
      if (turn.leaving(result) && (turn.hasDraft() || state.composerAttachments.length)
          && !confirm("会话已切换或清空。继续刷新将丢弃原会话的未发草稿和附件，继续吗？")) {
        block("已保留原草稿并暂停发送。请在原页面切回原会话，或刷新后放弃草稿。");
        return;
      }
      turn.adopt(result);
      state.conversation = result;
      state.conversationBlocked = false;
    } catch (error) {
      if (scope.current()) block("无法确认当前会话，请刷新对话后重试。");
    }
  }

  function taskActions(task) {
    const actions = ["打开原任务"];
    if (resumable(task.status) && (!task.card || ["continue","submit"].includes(task.card.action)))
      actions.push("继续原任务");
    if (task.status === "expired" && task.canRestore === true) actions.push("恢复原任务");
    if (task.status === "waiting_user" && task.canCancel === true) actions.push("取消原任务");
    return actions;
  }

  async function openCard(message, button, control) {
    const scope = getScope();
    const {activeId, revision, context} = state.conversation;
    const {task:{taskId, cardRevision}, seq} = message;
    const current = () => {
      if (control) return scope.current() && control.current();
      const page = state.conversation;
      const latest = page?.messages.findLast(m => taskOf(m)?.taskId === taskId);
      return scope.current() && selected()?.available && !saving && !state.hostChanging &&
        !state.conversationBlocked && page.activeId === activeId && page.revision === revision &&
        latest?.seq === seq && latest.task.cardRevision === cardRevision &&
        latest.task.card?.action === "open" && page.context?.viewId === context?.viewId;
    };
    if (button.disabled || !current()) return;
    const target = globalThis.open("about:blank", "_blank");
    if (!target) return toast("请允许此站点打开安全卡片后重试。", true);
    target.opener = null;
    button.disabled = true;
    try {
      const fields = control ? await control.fields() : {context:await turn.prepare(context)};
      if (!current() || target.closed) return target.close();
      const result = await api(path, {method:"POST", scope, csrf:true, timeoutMs:15000,
        body:{action:"openCard", expectedRevision:revision, conversationId:activeId,
          ticket:seq/2, ...fields}});
      const url = trustedInteractionUrl(result?.url);
      if (!current() || !url || target.closed) throw new Error();
      target.location.replace(url);
    } catch {
      target.close();
      if (scope.current()) {
        toast("卡片已变化或暂时无法打开，请核对最新状态。", true);
        await refresh();
      }
    } finally {
      button.disabled = false;
    }
  }

  async function taskAction(taskId, button, action, source) {
    if (button.disabled || state.conversationBlocked || saving || state.hostChanging) return;
    const scope = getScope();
    const {activeId, revision} = state.conversation;
    const task = source || linkedTask(state.conversation, taskId);
    const chatAction = action !== "打开原任务";
    const allowed = () => {
      if (!task || !selected()?.available || activeId !== state.conversation?.activeId ||
          revision !== state.conversation.revision) return false;
      const current = linkedTask(state.conversation, taskId);
      if (task.code !== current?.code || state.conversationBlocked || saving || state.hostChanging) return false;
      const form = $("#chat-form");
      if (task.cardRevision !== current.cardRevision || !taskActions(current).includes(action)) return false;
      return !chatAction || (!form.inert && !state.hostBlocked &&
        !form.elements.message.disabled && !state.activeStreams.size);
    };
    button.disabled = true;
    try {
      if (!allowed()) return toast("当前无法操作，请刷新共享会话并核对原任务。", true);
      if (action === "继续原任务" && task.card?.action === "submit" &&
          !confirm("确认提交「" + task.title + "」中已授权的当前事项？")) return;
      if (action === "恢复原任务" && !confirm("核对材料后为「" + task.title +
          "」换一张核对卡？旧卡失效，个人修改不会自动复制，请在新卡上重新核对并录入。")) return;
      if (await switchView(chatAction ? "chat" : "tasks") === false || !scope.current() || !allowed()) return;
      // Leave any unsent draft and its one-turn skill selection in the composer.
      if (chatAction && state.conversation.context) {
        const sourceMessage = state.conversation.messages.findLast(m => tasksOf(m).some(t => t.taskId === taskId));
        const context = sourceMessage ? {...state.conversation.context, focus:sourceMessage.seq / 2} : state.conversation.context;
        await executeChatMessage(action + " " + task.code, undefined, [], undefined, undefined, undefined,
          undefined, undefined, context);
      } else if (chatAction) await executeChatMessage(action + " " + task.code);
      else await loadTaskDetail(taskId);
    } finally {
      button.disabled = false;
    }
  }

  function cancellation(group, message) {
    const {seq, task, cancelConfirmation:request} = message;
    const label = document.createElement("span");
    label.textContent = task.title + " · 版本 " + request.version + " · 取消后原卡失效，不可恢复，不会提交业务。";
    group.append(label);
    const buttons = [];
    for (const accept of [true,false]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = accept ? "确认取消原任务" : "保留原任务";
      buttons.push(button);
      group.append(button);
      button.addEventListener("click", async () => {
        const {activeId,revision,messages} = state.conversation;
        if (button.disabled || saving || state.activeStreams.size || state.hostChanging || state.conversationBlocked) return;
        if (!messages.some(m => m.seq === seq && m.cancelConfirmation?.proof === request.proof)
            || Date.now() >= request.expires * 1000) return toast("该确认已失效，请重新核对原任务。",true);
        if (accept && !confirm("确认取消「" + task.title + "」（版本 " + request.version +
            "）？原核对卡将失效，取消后无法恢复。不会提交业务。")) return;
        buttons.forEach(b => { b.disabled = true; });
        const scope = getScope();
        try {
          const result = await api(path, {method:"POST",scope,csrf:true,timeoutMs:10000,body:{
            action:"taskCancel",conversationId:activeId,expectedRevision:revision,
            ticket:seq/2,proof:request.proof,confirm:accept}});
          if (scope.current() && result.canceled === accept) toast(accept ? "原任务已取消。" : "已保留原任务。");
        } catch {
          if (scope.current()) toast("未能确认处理结果，请核对原任务状态，勿重复操作。",true);
        }
        if (scope.current()) await refresh();
      });
    }
  }

  function appendSelection(node, selection) {
    const panel=document.createElement("details");
    const summary=document.createElement("summary");
    panel.className="oa-choices";
    panel.open=Boolean(selection.preview);
    summary.textContent=selection.reason || (selection.preview ? "核对候选范围" : "选择待办");
    panel.append(summary);
    node.append(panel);
    if (selection.reason) return;
    const checks=[], button=document.createElement("button"), share=document.createElement("button");
    share.type="button";
    share.className="secondary";
    share.textContent="同步选择";
    button.type="button";
    button.className="primary";
    const chosen=()=>checks.filter(c=>c.checked&&!c.disabled).map(c=>c.value);
    function update() {
      button.textContent="准备核对（"+chosen().length+" 项）";
      button.disabled=share.disabled=!chosen().length;
    }
    for (const item of selection.rows) {
      const label=document.createElement("label"),check=document.createElement("input");
      check.type="checkbox";
      check.value=String(item.number);
      check.disabled=Boolean(item.reason);
      check.checked=selection.preview&&!item.reason;
      check.addEventListener("change",update);
      checks.push(check);
      label.append(check,"第 "+item.number+" 项 · "+item.title+(item.reason?"（"+item.reason+"）":""));
      panel.append(label);
    }
    update();
    for (const action of [button,share]) action.addEventListener("click",async()=>{
      if (!chosen().length || state.activeStreams.size || state.conversationBlocked) return;
      if (turn.hasDraft() || state.composerAttachments.length || state.composerSkillChoice)
        return toast("请先处理草稿或取消引用，再确认所选范围。",true);
      button.disabled=share.disabled=true;
      const prefix=action===share?selection.prefix.replace(/^办理/,"同步"):selection.prefix;
      try {await executeChatMessage(prefix+" 第 "+chosen().join("、")+" 项待办");}
      finally {update();}
    });
    const actions=document.createElement("div");
    actions.className="oa-choices-actions";
    const hint=document.createElement("span");
    hint.className="oa-choices-hint";
    hint.textContent="仅准备核对，不提交审批";
    actions.append(button,share,hint);
    panel.append(actions);
  }

  function appendTaskActions(node, task, message) {
    const group = document.createElement("div");
    group.className = "shared-task-actions";
    const label = document.createElement("span");
    if (task.kind === "query" && task.status === "succeeded" && message.oaRows) return;
    if (task.card) {
      group.className += " shared-business-card";
      label.textContent = [task.title, task.card.progress, task.card.action !== "open" && task.card.label].filter(Boolean).join(" · ");
    } else label.textContent = [task.title, statusLabel(task.status),
      task.hostType && "原任务宿主 " + hostName(task)].filter(Boolean).join(" · ");
    group.append(label);
    if (task.card?.action === "open" && !message.cancelConfirmation) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "primary";
      button.textContent = task.card.label;
      button.addEventListener("click", () => openCard(message, button));
      group.append(button);
    }
    for (const action of taskActions(task)) {
      if (message.cancelConfirmation && action === "取消原任务") continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = task.card && action === "打开原任务" ? "查看详情" :
        action === "继续原任务" && task.card?.action === "submit" ? "提交已授权事项" : action;
      button.addEventListener("click", () => taskAction(task.taskId, button, action, task));
      group.append(button);
    }
    if (message.cancelConfirmation) cancellation(group,message);
    node.append(group);
  }

  // Read back the mounted controls in DOM order, including a filtered history page.
  function renderedItems(root) {
    return Array.from(root.children).filter(row => !row.hidden).flatMap(row =>
      Array.from(row.children, node => !node.hidden && itemRefs.get(node)).filter(Boolean));
  }

  function appendItems(node, message, historyPage, rowKey) {
    const {activeId, revision:expectedRevision} = state.conversation;
    const ticket = message.seq / 2;
    for (const item of message.items) {
      const {actionId, position, revision, proof, task, kind} = item;
      const group = document.createElement("div");
      group.className = "shared-task-actions shared-business-card";
      const label = document.createElement("span");
      const card = task?.card;
      const expired = Date.now() >= item.expires * 1000;
      label.textContent = [task?.title || item.title, task?.code, card?.progress,
        card?.action !== "open" && card?.label].filter(Boolean).join(" · ");
      group.append(label);
      if (item.summary) {
        const summary = document.createElement("span");
        summary.className = "item-summary";
        summary.textContent = item.overview || item.summary;
        group.append(summary);
        if (item.overview) {
          const details = document.createElement("details");
          const heading = document.createElement("summary");
          heading.textContent = "逐项核对本次范围";
          const content = document.createElement("div");
          content.className = "item-summary";
          content.textContent = item.summary;
          details.append(heading, content);
          group.append(details);
        }
      }
      const progress = item.readProgress;
      if (progress && !expired) {
        const note = document.createElement("span");
        note.className = "item-summary";
        note.textContent = "本次问题已取得 " + progress.completed + "/" + progress.total + " 项。" +
          (progress.pending ? "请分别核对，最后一项确认后按原问题合并整理。" :
            progress.completed < progress.total ? "仅可整理已取得的内容。" : "各项均已返回结果，实际读取范围见各项说明。");
        group.append(note);
      }
      let notify;
      if (!expired && item.oaRead && item.state === "waiting" && item.canNotifyOrigin === true) {
        const option = document.createElement("label");
        notify = document.createElement("input");
        notify.type = "checkbox";
        notify.checked = false;
        const caption = document.createElement("span");
        caption.textContent = "整理后只向发起问题的本人 TG 私聊发送完成提醒，不含正文";
        option.append(notify, caption);
        group.append(option);
      }
      const current = () => selected()?.available && !saving && !state.hostChanging && !state.conversationBlocked &&
        state.conversation.activeId === activeId && state.conversation.revision === expectedRevision &&
        (historyPage ? $("#conversation-history").open && $("#history-page").contains(group)
          : nodes.get(rowKey) === node && chat.contains(group));
      const control = {current, async fields() {
        const context = historyPage ? (historyPage.context || await historyPage.ready) : await turn.prepare(state.conversation.context);
        if (!context || !current() || Date.now() >= item.expires * 1000) throw new Error("Stale item");
        return {conversationId:activeId, expectedRevision, ticket, actionId, position, revision, proof, context};
      }};
      function button(text, click, primary=false) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = primary ? "primary" : "secondary";
        b.textContent = text;
        b.addEventListener("click", () => click(b));
        group.append(b);
        return b;
      }
      const choices = [];
      const continueLabel = item.internalRead ? "按原题只读联查" : "整理本次确认结果";
      const lock = decisionKey(ticket, item);
      const readKey = actionId + ":" + (item.state === "waiting" ? revision + 2 : revision);
      const composing = () => turn.hasDraft() || state.composerAttachments?.length || state.composerSkillChoice
        || state.composerSkillTrial || state.turnNeedsReview;
      function summarize(context) {
        if (item.internalRead === true)
          return executeChatMessage("我已确认材料和本次内部只读联查。请按原题核对并答复，不外发、不写入。",
            undefined, [], undefined, undefined, undefined, undefined, undefined, context, undefined, true);
        return executeChatMessage("我已完成确认。请根据本次确认的结果逐项完成原问题中的答复要求，包括计算、格式和后续内容。不要重复发起同一查询或执行其他操作。",
          undefined, [], undefined, undefined, undefined, undefined, undefined, context);
      }
      async function decide(decision) {
        if (!current() || state.activeStreams.size || decisionLocks.has(lock) || choices.some(b => b.disabled)) return;
        const retry = decision === "retry";
        if (retry && !confirm("确认提交「" + task.title + " · " + task.code + "」中已授权的当前事项？")) return;
        if (!retry && kind === "card" && !confirm("确认取消「" + task.title + " · " + task.code + "」？本卡将失效，无法恢复。不会提交业务。")) return;
        choices.forEach(b => { b.disabled = true; });
        const scope = getScope();
        const epoch = selected()?.epoch;
        const host = state.hostChoices?.default_instance_id;
        const recovered = decision === "resume";
        const manual = decision === "summarize";
        if (item.oaRead || item.resumeAnswer) handledReads.add(readKey);
        const notifyOrigin = notify?.checked === true;
        if (notify) notify.disabled = true;
        let completed = manual || recovered ? revision : null;
        const ready = ctx => state.conversation?.activeId === activeId && selected()?.epoch === epoch
          && state.conversation.revision === expectedRevision && state.hostChoices?.default_instance_id === host
          && ctx?.seen?.some(pair => pair[0] === ticket)
          && ctx.items?.some(entry => entry[0] === ticket && entry[1] === actionId
            && entry[2] === position && entry[3] === completed)
          && state.conversation.messages?.some(msg => msg.seq === 2 * ticket && msg.items?.some(
            i => i.actionId === actionId && i.revision === completed && i.state === "completed"));
        if (manual && historyPage) {
          try {
            const {context:quotation} = await control.fields();
            const latest = await turn.prepare(state.conversation.context);
            if (!current() || !scope.current() || state.activeStreams.size || state.hostBlocked
                || !latest || composing() || latest.page !== quotation.page
                || state.hostChoices?.default_instance_id !== host) return;
            $("#conversation-history").close();
            return summarize({...latest, quotation, reply:ticket, confirmedItem:[actionId, revision]});
          } catch {
            if (scope.current()) toast("未能取得原事项的展示回执，请刷新后核对。", true);
            return;
          }
        }
        let submitted = false;
        if (!manual && !recovered) try {
          decisionLocks.add(lock);
          const action = retry ? "resumeItem" : kind === "confirm" ? "decideAction" : "cancelItem";
          const read = item.oaRead && decision === "confirm";
          const viewId = state.conversation.context?.viewId;
          const fields = await control.fields();
          const ctx = fields.context;
          if (!current() || !scope.current() || state.activeStreams.size ||
              (!historyPage && state.conversation.context?.viewId !== viewId) || !ctx.page ||
              !ctx.seen?.some(pair => pair[0] === ticket) ||
              !ctx.items?.some(ref => ref[0] === ticket && ref[1] === actionId &&
                ref[2] === position && ref[3] === revision && ref[4] === proof)) throw new Error("Stale decision");
          submitted = true;
          const response = await api(path, {method:"POST", scope, csrf:true, timeoutMs:read ? 90000 : 60000,
            body:{action, ...(retry ? {} : {decision}), ...fields, ...(read ? {resumeAnswer:true} : {}),
              ...(read && notifyOrigin ? {notifyOrigin:true} : {})}});
          if (scope.current() && response?.state === "unknown")
            toast("结果未知，请先核验原业务状态，勿重复操作。",true);
          if (scope.current() && kind === "confirm" && decision === "confirm"
              && response?.state === "completed" && response?.autoContinue === true
              && response.resultRevision === revision + 2)
            completed = response.resultRevision;
        } catch (error) {
          if (!submitted || error?.status === 409 && error.code === "CONVERSATION_CHANGED") {
            retryOnRefresh.add(lock);
            if (scope.current()) toast("事项状态已变化，请核对刷新后的事项再选择。", true);
          } else if (scope.current()) toast("未能确认处理结果，请核对该项状态，勿重复操作。",true);
        }
        if (scope.current()) {
          if (historyPage && current()) $("#conversation-history").close();
          // A concurrent invalidation may replace the signed view while its
          // presentation is pending. Reacquire only that receipt, never the
          // decision or a continuation that has already been submitted.
          if (!completed) return refresh();
          let autoContext;
          receiptReads++;
          try {
            for (let attempt = 0; attempt < 3 && scope.current(); attempt++) {
              const refreshed = await refresh({priority:true});
              if (!scope.current()) return;
              const ctx = state.conversation?.context;
              if (!refreshed || !ready(ctx)) continue;
              if (!manual && ctx.seen.some(([seq]) => seq > ticket)) return;
              if (!selected()?.available || state.activeStreams.size || state.conversationBlocked || state.hostBlocked) return;
              try {
                if (!ready(await turn.prepare(ctx))) continue;
              } catch {
                continue;
              }
              if (!scope.current() || state.activeStreams.size || state.conversationBlocked || state.hostBlocked
                  || !selected()?.available || state.hostChanging || state.conversationSwitching) return;
              const latest = state.conversation?.context;
              if (latest?.viewId !== ctx.viewId || !ready(latest)) continue;
              autoContext = {...latest, reply: ticket, confirmedItem: [actionId, completed]};
              break;
            }
          } finally {
            receiptReads--;
          }
          if (autoContext) {
            if (composing()) {
              toast(`已保留输入内容。请处理草稿后，在原确认项点击“${continueLabel}”。`);
              return;
            }
            return summarize(autoContext);
          }
          if (scope.current() && state.conversation?.activeId === activeId)
            toast(`已确认，但未取得最新展示回执。刷新后请在原确认项点击“${continueLabel}”。`, true);
        }
      }
      if (!expired && item.state === "completed" && kind === "confirm" && item.canSummarize === true) {
        choices.push(button(continueLabel, () => decide("summarize")));
        if (!historyPage && item.resumeAnswer === true) queueMicrotask(() => {
          if (!current() || document.hidden || handledReads.has(readKey) || receiptReads ||
              state.activeStreams.size || state.hostBlocked || state.conversationSwitching ||
              state.conversation.pendingTurns?.length || composing()) return;
          // A closed tab may have lost the decision response. Only resume the
          // local answer after obtaining a newly rendered receipt. Never re-post a decision.
          void decide("resume").catch(() => toast("结果已保留。请在原确认项选择整理。", true));
        });
      }
      if (!expired && item.state === "waiting") {
        if (card?.action === "open" && kind !== "cancellation")
          button(card.label, b => openCard({task, seq:message.seq}, b, control), true);
        if (kind === "confirm" || kind === "cancellation" && task?.canCancel) {
          choices.push(button(kind === "confirm" ? (item.oaRead ?
            (progress?.pending > 1 ? "确认读取此项" : "确认读取并整理") :
            item.internalRead ? "确认材料并只读联查" : "确认执行") : "确认取消原任务", () => decide("confirm"), true),
            button(kind === "confirm" ? "拒绝" : "保留原任务", () => decide("reject")));
        } else if (kind === "card" && task?.canCancel) {
          choices.push(button("取消原任务", () => decide("confirm")));
        }
        if (decisionLocks.has(lock)) {
          choices.forEach(b => { b.disabled = true; });
          if (notify) notify.disabled = true;
        }
      }
      if (validTaskRef(task)) {
        if (!expired && kind === "card" && resumable(task.status) && card?.action === "submit") {
          const submit = button("提交已授权事项", () => decide("retry"), true);
          choices.push(submit);
          if (decisionLocks.has(lock)) submit.disabled = true;
        }
        else if (resumable(task.status) && card?.action === "continue")
          button("继续原任务", b => taskAction(task.taskId, b, "继续原任务", task));
        if (task.status === "expired" && task.canRestore === true)
          button("恢复原任务", b => taskAction(task.taskId, b, "恢复原任务", task));
        if (kind !== "login")
          button("查看详情", b => taskAction(task.taskId, b, "打开原任务", task));
      }
      if (!expired && item.toolFiles?.length)
        sharedFiles({node:group, message:item, document, state, api, getScope, toast, control});
      itemRefs.set(group, [ticket, actionId, position, revision, proof]);
      node.append(group);
    }
  }

  // Only central messages belong in this view. Never merge the host's private
  // timeline, task cards or dispatch history into the shared conversation.
  function render(refreshedDecisions) {
    if (!selected()?.available) {
      clearNodes();
      turn.suspend();
      if (state.conversation?.capabilities?.unified && state.conversation.access === "choose") {
        const card = document.createElement("section");
        card.className = "chat-guide-card";
        const heading = document.createElement("h3");
        heading.textContent = "请选择要继续的会话";
        const desc = document.createElement("p");
        desc.textContent = "升级前各端停留在不同话题。选定一个会话或新建对话后，网页与已获准的 Telegram 入口会自动同步跟随。";
        const actions = document.createElement("div");
        actions.className = "chat-guide-actions";
        const createBtn = document.createElement("button");
        createBtn.type = "button";
        createBtn.className = "primary";
        createBtn.textContent = "＋ 新建对话";
        createBtn.addEventListener("click", () => directory?.navigate());
        const browseBtn = document.createElement("button");
        browseBtn.type = "button";
        browseBtn.className = "secondary mobile-guide-browse";
        browseBtn.textContent = "打开会话列表";
        browseBtn.addEventListener("click", () => directory?.openDrawer?.());
        actions.append(createBtn, browseBtn);
        card.append(heading, desc, actions);
        chat.replaceChildren(card);
      } else {
        chat.replaceChildren();
      }
      return;
    }
    const rows = [];
    const older = turn.previous();
    if (older) rows.push(older);
    const keys = new Set();
    const versions = new Map(state.conversation.context?.seen || []);
    for (const message of state.conversation.messages) {
      const linked = taskOf(message);
      const task = linked?.card && linkedTask(state.conversation, linked.taskId) !== linked ? null : linked;
      const media = message.role === "assistant" && message.contextUsage?.media;
      const hasFiles = message.sharedFiles?.length || message.toolFiles?.length || media?.id;
      // Task status can change on a different client without a new message.
      const fileKey = hasFiles ? "files:" + JSON.stringify([state.conversation.revision, media?.id, media?.page, message.sharedFiles?.map(f=>f.id), message.toolFiles?.map(f=>f.id)]) : "";
      const cancelKey = message.cancelConfirmation ? "cancel-" + state.conversation.revision : "";
      const origins = (message.businessOrigins || []).map(origin => {
        const item = state.conversation.conversations.find(c => c.id === origin.id && c.available);
        return item && {id:item.id, title:item.title, created:origin.created};
      }).filter(Boolean);
      const use = message.role === "assistant" && message.skillUse;
      const skillKey = use ? use.event_id + "/" + (use.feedback?.receipt?.feedback_id || "") : "";
      const timeline = "shared:" + state.conversation.activeId + ":" + selected().epoch + ":" + message.seq + ":" + (message.readOnlyHistory ? message.text : "") + JSON.stringify([origins,message.oaRows]) + ":" + (versions.get(Math.ceil(message.seq/2)) || "") + cancelKey + fileKey + skillKey + (message.document ? JSON.stringify(message.document) : "") + (task ? ":" + JSON.stringify([task.code, task.card, task.status, task.cardRevision, task.canRestore, task.canCancel, task.hostType, task.instanceId]) : "");
      const key = (message.items ? timeline + JSON.stringify([state.conversation.revision, message.items]) : timeline)
        + (message.databaseOriginals ? JSON.stringify(message.databaseOriginals) : "");
      keys.add(key);
      if (refreshedDecisions?.size && message.items?.some(item =>
          refreshedDecisions.has(decisionKey(message.seq / 2, item)))) releaseNode(key);
      if (!nodes.has(key)) {
        const channel = message.channel === "telegram" ? "Telegram" : "网页";
        const skill = message.role === "assistant" && message.skill;
        const sourceLabel = [message.role === "user" && hostName(message), channel,
          ...(skill ? [skill.name || skill.id, skill.version, profileLabel(skill.profile, skill.conversation_mode), skill.source_id,
            {picker:"本轮选择", named:"按名称或 ID 指定", default:"会话默认", auto:"自动匹配",
              original:"沿用原任务或引用", proposal:"中央核验提案"}[skill.via]] : []),
        ].filter(Boolean).join(" · ");
        const rendered = origins.length
          ? {...message, text:"其他会话有匹配记录。请进入原会话核对后继续，本次未办理。"}
          : cardMessage(message, linked);
        const node = messageElement({...rendered, timestamp:message.createdAt, sourceLabel});
        if (skill?.read) {
          const read = skill.read;
          const period = read.date_basis === "comment_created_at" ? "评论发表日期" : "日志日期";
          const kind = read.capability === "database.comments.analyze" ? "评论" : "日志";
          const note = document.createElement("p");
          note.className = "skill-read-note";
          note.textContent = `中央已读取 ${read.matching} 条${kind} · ${period}从 ${read.start_date} 至 ${read.end_date_exclusive}（不含）`
            + (read.matching === 0 ? " · 请核对来源、人员编号和日期，未自动扩大范围" : "")
            + (skill.id === "similar-cases" ? " · 未另行补查" : "");
          node.append(note);
        }
        if (skill && use && appendSkillFeedback) {
          const release = appendSkillFeedback(node, {...skill, ...use});
          if (release) feedback.set(key, release);
        }
        if (message.oaRows) appendSelection(node,message.oaRows);
        if (message.role === "assistant" && message.databaseOriginals?.length) {
          const details = document.createElement("details");
          const summary = document.createElement("summary");
          summary.textContent = `查看数据库原文（${message.databaseOriginals.length} 项）`;
          details.append(summary);
          for (const item of message.databaseOriginals) {
            if (!/^[a-z][a-z0-9_-]{0,63}$/.test(item.source) || !/^\d{1,19}$/.test(item.log)
                || !Number.isSafeInteger(item.sourceRevision) || item.sourceRevision < 1
                || !/^[a-f0-9]{64}$/.test(item.revision)) continue;
            const link = document.createElement("a");
            const comment = /^\d{1,19}$/.test(item.comment) && /^[a-f0-9]{64}$/.test(item.commentRevision);
            link.href = `/database/logs/${item.source}/${item.log}?revision=${item.revision}`
              + `&source_revision=${item.sourceRevision}`
              + (comment ? `&comment_revision=${item.commentRevision}#comment-${item.comment}` : "");
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = `${item.source} · ${item.label} · ${comment ? "评论 " + item.comment : "日志 " + item.log}`;
            const line = document.createElement("p");
            line.append(link);
            details.append(line);
          }
          if (details.children.length > 1) node.append(details);
        }
        for (const origin of origins) {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "secondary";
          const time = new Date(origin.created * 1000).toLocaleString("zh-CN", {dateStyle:"short", timeStyle:"short"});
          button.textContent = "查看原会话 · " + origin.title + " · " + time;
          button.addEventListener("click", () => state.conversation?.capabilities?.unified && directory
            ? directory.navigate(origin) : change({action:"select", conversationId:origin.id}));
          node.append(button);
        }
        if (task) appendTaskActions(node, task, message);
        if (message.items) appendItems(node, message, undefined, key);
        if (hasFiles) sharedFiles({node,message,document,state,api,getScope,refresh,toast,confirm,executeChatMessage});
        turn.actions(node, message);
        node.dataset.timelineKey = timeline;
        nodes.set(key, node);
      }
      rows.push(nodes.get(key));
    }
    for (const key of nodes.keys()) if (!keys.has(key)) releaseNode(key);
    if (!state.activeStreams.size) for (const item of state.conversation.pendingTurns||[]) {
      const display = state.hostChoices?.items?.find(h => h.instance_id === item.instance)?.display_name
        || state.conversation.endpoints?.find(e => e.instanceId === item.instance)?.label?.split(" · ")[0]
        || item.instance;
      rows.push(messageElement({role:"system",text:display+" · "+(item.state==="queued"?"已受理，等待宿主处理":"正在后台处理")}));
    }
    rows.push(...state.localMessages.values());
    for (const live of state.liveMessages.values()) rows.push(live.item);
    emptySummary = null;
    if (!rows.length) {
      if (state.conversation?.capabilities?.unified) {
        const empty = document.createElement("section");
        empty.className = "chat-empty-card";
        const mark = document.createElement("span");
        mark.className = "brand-mark";
        mark.setAttribute("aria-hidden", "true");
        const lead = document.createElement("strong");
        lead.textContent = "发送文字或添加附件，开始对话。";
        emptySummary = document.createElement("p");
        syncEmptySummary(selected());
        empty.append(mark, lead, emptySummary);
        rows.push(empty);
      } else {
        rows.push(messageElement({role:"system", text:"发送文字或添加附件，开始对话。"}));
      }
    }
    reconcileChildren(chat, rows);
    turn.render();
  }

  let headChannel = null;

  function currentAccountId() {
    return state.account?.accountId || state.account?.account_id || "";
  }

  function openHeadChannel() {
    if (headChannel || typeof globalThis.BroadcastChannel !== "function") return headChannel;
    try {
      headChannel = new globalThis.BroadcastChannel("agentbridge-workspace-head");
      headChannel.unref?.();
      headChannel.onmessage = event => {
        const msg = event?.data;
        const accountId = currentAccountId();
        if (!msg || !accountId || msg.accountId !== accountId) return;
        void handleHeadEvent(msg);
      };
    } catch {
      headChannel = null;
    }
    return headChannel;
  }

  function closeHeadChannel() {
    if (!headChannel) return;
    try { headChannel.close(); } catch {}
    headChannel = null;
  }

  function broadcastHead(head) {
    const accountId = currentAccountId();
    const channel = openHeadChannel();
    if (!channel || !accountId || !head) return;
    try {
      channel.postMessage({
        accountId,
        revision: head.revision,
        activeId: head.activeId,
        epoch: head.epoch,
        access: head.access,
        activity: head.activity,
      });
    } catch {}
  }

  const selectionDialogs = [panel, $("#memory-panel"), $("#conversation-history"), $("#thread-edit"), $("#thread-defaults")];
  const selectionDialogOpen = () => selectionDialogs.some(dialog => dialog?.open);
  const canFollow = () => state.webPage && state.conversation?.capabilities?.unified && !state.conversationBlocked;
  const selectionBusy = () => saving || state.hostChanging || directory?.isBusy() || state.composerSkillTrial;
  let deferredSelection = null;

  // A live SSE stream only announces a change once. Keep one invalidation
  // for this page, never a queued target, task or draft from another tab.
  function clearDeferredSelection() {
    if (deferredSelection) deferredSelection.scope.clearTimer(deferredSelection.timer);
    deferredSelection = null;
  }

  function deferSelection() {
    const scope = getScope();
    if (!scope.current()) return;
    if (deferredSelection?.scope !== scope) {
      clearDeferredSelection();
      deferredSelection = {scope, account:state.account, page:state.webPage, timer:null};
    }
    // Dialogs and hidden tabs resume on events. Other short-lived guards
    // have no close event, so recheck locally without polling the server.
    if (document.visibilityState === "hidden" || selectionDialogOpen() || deferredSelection.timer != null) return;
    const pending = deferredSelection;
    pending.timer = scope.timeout(() => {
      if (pending !== deferredSelection) return;
      pending.timer = null;
      return resumeSelection();
    }, 500);
  }

  function resumeSelection() {
    const pending = deferredSelection;
    if (!pending) return;
    if (!pending.scope.current() || pending.account !== state.account || pending.page !== state.webPage || !canFollow())
      return clearDeferredSelection();
    if (document.visibilityState === "hidden" || selectionDialogOpen() || selectionBusy() || polling)
      return deferSelection();
    clearDeferredSelection();
    return state.activeStreams.size ? followSelection() : refresh();
  }

  async function handleHeadEvent(head) {
    if (!head || !canFollow()) return;
    const previous = state.conversation;
    if (!Number.isSafeInteger(head.revision) || head.revision < previous.revision) return;
    const sameSelection = head.revision === previous.revision && head.access === previous.access &&
        head.activeId === (previous.create ? null : previous.activeId);
    if (sameSelection && (state.activeStreams.size || head.activity === previous.activity)) return;
    if (document.visibilityState === "hidden" || selectionDialogOpen() || selectionBusy()) return deferSelection();
    clearDeferredSelection();
    if (state.activeStreams.size) {
      // Wait for an in-flight blank-conversation creation stream to finish so
      // its own head event does not tear down live progress and cancel controls.
      if ([...state.activeStreams.values()].some(s => s.creating)) return;
      // Disposing only this reader is safe once the server durably accepted
      // the request. In particular, never forward an unacknowledged send.
      if ([...state.activeStreams.values()].every(s => s.durable) && state.activeView === "chat") {
        await refresh({detach:true});
      }
      return;
    }
    await refresh({priority: !sameSelection});
  }

  // A change notification only invalidates our view. Never accept messages,
  // task state or a new target from the lightweight selection check.
  async function followSelection() {
    if (polling || !canFollow() || document.visibilityState === "hidden") return;
    if (selectionDialogOpen() || selectionBusy()) return deferSelection();
    const scope=getScope(), previous=state.conversation;
    polling=true;
    try {
      const head=await api(path,{scope,timeoutMs:5000,method:"POST",csrf:true,body:{desktop:1,action:"selection"}});
      if (!scope.current() || state.conversation !== previous) return;
      broadcastHead(head);
      await handleHeadEvent(head);
    } catch {
      // Periodic full refresh, foregrounding and the atomic send precondition
      // are independent of this optional early update.
    } finally {polling=false;}
  }
  function follow(result) {
    const previous = state.conversation;
    saveReading?.();
    const parked = directory?.saveDraft(previous);
    resetChat?.();
    state.activeStreams.clear();
    turn.reset();
    memory.reset();
    clearNodes();
    clearSendError();
    state.liveMessages.clear();
    state.localMessages.clear();
    $("#chat-form").elements.message.value="";
    state.composerAttachments=[];
    resetComposer?.();
    state.conversation=result;
    turn.adopt(result);
    state.conversationBlocked=false;
    alignHost?.();
    directory?.restoreDraft();
    if (parked && directory.hasDraft(previous)) {
      const active = selected();
      toast(active ? "会话已切换至「" + active.title + "」，原草稿已暂存，切回可继续编辑。"
        : "会话已切换，原草稿已暂存，切回原会话可继续编辑。");
    }
  }

  function applySelection(result) {
    const switched = !turn.owns(result);
    if (switched) follow(result);
    else state.conversation = result;
    sync();
    render();
    if (switched) restoreReading ? restoreReading() : scrollChat(true);
  }

  async function refresh({switchingHost = false, detach = false, reconcile = false, priority = false,
                          refreshDirectory = false} = {}) {
    if (receiptReads && !priority && !switchingHost && !detach && !reconcile) {
      if (canFollow()) deferSelection();
      return false;
    }
    // Do not tear down a reader before the central service has accepted the send.
    const busy = () => saving || (state.conversationSwitching && !reconcile) ||
      (state.hostChanging && !switchingHost) || (state.activeStreams.size &&
        (!detach || [...state.activeStreams.values()].some(s => !s.durable || s.creating)));
    if (busy() || panel.open) return false;
    const recovering = state.conversationBlocked;
    if (recovering && (!state.conversation?.activeId || !state.hostChoices)) return false;
    const scope = getScope().replace("conversation-read");
    // Only a read started after an explicit rejection may replace those
    // controls. Failed or superseded reads leave the locks intact.
    const rejected = new Set(retryOnRefresh);
    try {
      const result = await request(scope);
      if (!scope.current() || busy() || (state.activeStreams.size && turn.owns(result))) return false;
      const previous = state.conversation;
      if (result.capabilities?.unified && directory) {
        if (result.revision < previous.revision) return false;
        if (!turn.owns(result)) {
          if (selectionDialogOpen()) { deferSelection(); return false; }
          if (state.composerSkillTrial) return false;
          applySelection(result);
          return true;
        }
        state.conversationBlocked=false;
      } else if (recovering) {
        if (!turn.owns(result) || !result.context) return false;
        state.conversationBlocked = false;
      } else if (result.revision !== previous.revision || !turn.owns(result)) {
        block("会话已在其他页面或设备上更改，请刷新对话后核对。");
        return false;
      }
      const oldPreference = selected()?.preferenceRevision;
      state.conversation = result;
      if (oldPreference !== selected()?.preferenceRevision) refreshPicker?.();
      sync({refreshDirectory});
      if (result.activeId || result.capabilities?.unified) {
        for (const key of rejected) {
          decisionLocks.delete(key);
          retryOnRefresh.delete(key);
        }
        render(rejected);
        if (result.messages.at(-1)?.seq !== previous.messages.at(-1)?.seq) scrollChat();
      }
      return true;
    } catch (error) {
      if (scope.current()) toast("未能更新会话，请刷新对话后重试。", true, "conversation-load");
      return false;
    }
  }

  async function change(body) {
    if (saving || state.hostChanging || state.conversationSwitching || state.conversationBlocked || state.activeStreams.size) return;
    const preference = body.action === "preference";
    const switching = ["create", "select"].includes(body.action)
      || body.action === "close" && body.conversationId === state.conversation.activeId;
    const hasDraft = turn.hasDraft() || state.composerAttachments.length
      || state.composerSkillChoice || state.composerSkillTrial;
    if ((switching || body.action === "clear") && hasDraft &&
        !confirm("当前及其他事项未发送的草稿和附件将丢失，继续吗？")) return;
    const scope = getScope();
    scope.replace("conversation-read").dispose();
    saving = panel.inert = true;
    sync();
    status.textContent = "正在保存…";
    try {
      const result = await request(scope, body);
      scope.assertCurrent();
      if (preference) {
        if (result.activeId !== body.conversationId || result.revision < state.conversation.revision ||
            (!result.capabilities?.unified && result.revision === state.conversation.revision)) {
          block("未能确认会话设置，请刷新对话后核对。");
          return;
        }
        state.conversation = result;
        render();
        broadcastHead(result);
        toast("已更新此会话所有成员的默认助手设置。");
        return true;
      }
      if (result.capabilities?.unified && directory) {
        if (result.revision < state.conversation.revision) throw Error("stale selection");
        if (panel.open) panel.close();
        applySelection(directory.decorate(result));
        return true;
      }
      // Legacy private timelines require a new session reader.
      await reload(switching || (body.action === "clear" && Boolean(hasDraft)));
    } catch (error) {
      if (!scope.current()) return;
      if (preference && canFollow() && error.code === "CONVERSATION_CHANGED") {
        toast("会话或默认助手已变化，正在刷新，请核对后再保存。", true);
        deferSelection();
      } else if (error.code === "CONVERSATION_CHANGED") block("会话已更改，请刷新对话后核对。");
      else if (preference && error.code === "INVALID_REQUEST") toast("默认助手未保存，请核对版本、模式和数据源。", true);
      else if (preference) block("未能确认会话设置，请刷新对话后核对。");
      else if (panel.open) status.textContent = error.message;
      else toast("操作未完成，请刷新核对会话状态。",true);
    } finally {
      if (scope.current()) {
        saving = panel.inert = false;
        sync();
      }
    }
  }

  function savePreference(skillChoice) {
    const active = selected();
    if (!active?.available || state.conversation.create || !active.endpointIds.includes(currentWeb()?.id)) return;
    return change({action:"preference", conversationId:active.id, skillChoice,
      ...(active.preferenceRevision ? {preferenceRevision:active.preferenceRevision} : {})});
  }

  function renderPanel() {
    const {conversations, endpoints, activeId} = state.conversation;
    const web = currentWeb();
    const list = $("#conversation-list");
    list.replaceChildren();
    const ordered = [...conversations].sort((a,b) => Number(b.id === activeId) - Number(a.id === activeId));
    for (const item of ordered) {
      const active = activeId === item.id;
      const row = document.createElement("section");
      const name = document.createElement("strong");
      name.textContent = active ? "当前 · " + item.title : item.title;
      const members = document.createElement("p");
      members.textContent = item.endpointIds.map(id => {
        const endpoint = endpoints.find(e => e.id === id);
        if (!endpoint) return "已不可用";
        return endpoint.label + (endpoint.channel === "telegram" && endpoint.activeId === item.id ? "（使用中）" : "");
      }).join("、");
      row.append(name, members);
      if (item.available && item.skillChoice) {
        const setting = document.createElement("p");
        setting.textContent = "会话默认 · " + preferenceLabel(item);
        row.append(setting);
      }
      function action(id, label, confirmation) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "secondary";
        button.textContent = label;
        if (active) button.id = "conversation-" + id;
        button.addEventListener("click", () => {
          if (!confirmation || confirm(confirmation)) return change({action:id, conversationId:item.id});
        });
        row.append(button);
        return button;
      }
      if (active) {
        action("clear", "清空记录", "清空「" + item.title + "」在所有成员间共享的历史？此操作无法撤销。");
      } else {
        const member = item.endpointIds.includes(web?.id);
        const hasWeb = endpoints.some(e => e.channel === "web" && item.endpointIds.includes(e.id));
        const label = !item.available ? "成员已失效" : !hasWeb ? "仅 Telegram" : member ? "进入会话" : "请先切换宿主";
        action("select", label).disabled = !item.available || !member;
      }
      const close = action("close", "永久关闭", "永久关闭「" + item.title + "」？所有成员将退出，中央历史将被清除。");
      close.classList.add("conversation-danger");
      list.append(row);
    }
    create.hidden = !web;
    status.textContent = web ? "" : "请先将默认宿主切换到支持共享会话的实例。";
    const field = $("#conversation-endpoints");
    const legend = document.createElement("legend");
    legend.textContent = "选择加入的成员";
    field.replaceChildren(legend);
    inputs = endpoints.map(endpoint => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = endpoint.id;
      input.disabled = endpoint.id === web?.id;
      input.checked=input.disabled||Boolean(state.conversation.defaultScope?.endpointIds.includes(endpoint.id));
      const text = document.createElement("span");
      text.textContent = endpoint.label + (input.disabled ? "（当前网页）" : "");
      label.append(input, text);
      field.append(label);
      return input;
    });
  }

  function bind() {
    directory?.bind();
    turn.bind();
    memory.bind();
    for (const dialog of selectionDialogs) dialog?.addEventListener("close", resumeSelection);
    document.addEventListener?.("visibilitychange", resumeSelection);
    openHeadChannel();
    open.addEventListener("click", async () => {
      if (state.activeStreams.size) return toast("请等待当前回复完成后再管理会话。", true);
      if (!await refresh()) return;
      renderPanel();
      panel.showModal();
    });
    $("#conversation-dismiss").addEventListener("click", () => panel.close());
    panel.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
    create.addEventListener("submit", event => {
      event.preventDefault();
      const endpointIds = inputs.filter(input => input.checked).map(input => input.value);
      if (endpointIds.length > 32) {
        status.textContent = "一个会话最多可加入 32 个成员。";
        return;
      }
      if (!title.value.trim()) {
        status.textContent = "请输入会话名称。";
        return title.focus();
      }
      return change({action:"create", title:title.value.trim(), endpointIds});
    });
  }
  return {directory, bind, reset, sync, block, load, refresh, followSelection, handleHeadEvent, broadcastHead, render, turn, clearSendError, failSend, savePreference,
    continueTask:(taskId, button) => taskAction(taskId, button, "继续原任务")};
}

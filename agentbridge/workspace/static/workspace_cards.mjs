import { canContinueSharedTask, linkedTask } from "./workspace_conversations.mjs";
import { completedInteractionPresentation, taskCardStatusForInteraction,
  taskCardStatusMessage, displayTaskTitle, skillProfileLabel, taskPlanProgress,
  taskPlanFailurePresentation, interactionLabel, interactionActionLabel,
  escapeClass, formatTime, statusLabel, eventLabel, taskInteractions,
  actionableTaskInteractions, batchItemStatusLabel, interactionStateLabel, trustedInteractionUrl,
  TERMINAL_TASK_STATES, businessExecutionPresentation, taskResultTitle, taskPrimaryAction, oaLoginPresentation, oaExpiredPresentation, oaRecoveryPresentation, workLogExpiryMessage, executionWaitMessage } from "./workspace_results.mjs";

import { reconcileChildren } from "./workspace_dom.mjs";
import { markWorkspaceTiming } from "./workspace_performance.mjs";
import { createActionableResults } from "./workspace_actionable.mjs";
import { renderWorkLogComparison } from "./workspace_work_log_comparison.mjs";
import { createOaPendingRecovery } from "./workspace_recovery.mjs";
import {createBatchRemaining} from './workspace_batch_remaining.mjs';
import { createOaHistoryResults, oaHistoryPresentation } from './workspace_oa_history.mjs';

export function createTaskCards({ document, state = {}, $, renderChatTimeline, scrollChat, setTimelineNode, loadTaskDetail, switchView, continueTask, emptyState, appendArtifactList, renderTaskPlan,
  compareWorkLog, getViewScope, restartOaLogin, submitTaskFeedback, submitSkillFeedback, prepareTargets, refreshQuery, queryRemaining, probeRecovery, prepareRecovery, loadHistoryPage, onWatch, openPreparation, viewState, getScope, makeFeedbackRequestKey = () => crypto.randomUUID() }) {
  const views = new WeakMap();
  const detailViews = new WeakMap();
  const taskListRows = new Map();
  const clocks = new Map();
  let clockTimer = null, clockScope = null;
  state.taskFeedback ||= new Map();
  const remaining = createBatchRemaining({document,state,queryRemaining,getScope,makeKey:makeFeedbackRequestKey});
  const oaHistory = createOaHistoryResults({document,state,getScope,loadHistoryPage,onWatch});
  const recovery = createOaPendingRecovery({document, state, probeRecovery, prepareRecovery, getScope,
    makeRequestKey:makeFeedbackRequestKey, openTask: async taskId => {
      if (await switchView("tasks") === false) return;
      return loadTaskDetail(taskId);
    }});
  const actionable = createActionableResults({ document, state, prepareTargets, refreshQuery, getScope, viewState,
    openPreparation: openPreparation || (async taskId => {
      if (await switchView("tasks") === false) return;
      return loadTaskDetail(taskId);
    }) });
  let feedbackViewId = 0;
  const element = (tag, className = "") => {
    const node = document.createElement(tag);
    node.className = className;
    return node;
  };
  const text = (node, value) => {
    const next = String(value ?? "");
    if (node.textContent !== next) node.textContent = next;
  };
  const updateHistoryTaskRow = (taskId, presentation) => {
    const row = taskListRows.get(taskId);
    if (!row || !presentation) return;
    text(row.status, presentation.label);
    row.bar.className = `task-status-bar ${presentation.statusClass}`;
  };
  const remainingQueryCopy = result => {
    const scopes=(result.actionableResults || []).map(group=>group.remaining).filter(Boolean);
    if(!scopes.length) return '';
    if(scopes.some(scope=>scope.blocked)) return '原批次剩余范围尚未核验，未展示或开放办理；请回原批次重新核对。';
    const count=field=>scopes.reduce((sum,item)=>sum+(Number.isSafeInteger(item[field]) ? item[field] : 0),0);
    return `本轮核对原批次剩余 ${count('requestedCount')} 项：仍匹配 ${count('matchedCount')} 项，当前待办未找到 ${count('missingCount')} 项，资格变化 ${count('changedCount')} 项。仅仍匹配项可重新选择；未找到不代表已成功。`;
  };
  const historicalQuery = result => Boolean(result.actionableResults?.length) && result.actionableResults.every(group =>
    group.selectionExpired === true || Boolean(group.expiresAt) && Date.parse(group.expiresAt) <= Date.now());
  const queryResultCopy = result => {
    const groups = result.actionableResults || [];
    if (!groups.length) return '';
    const count = groups.reduce((sum, group) => sum + (group.coverage === 'partial' && Number.isSafeInteger(group.coverageInfo?.returnedCount)
      && group.coverageInfo.returnedCount >= 0 ? group.coverageInfo.returnedCount : group.targets.length), 0);
    if (groups.some(group => group.coverage === 'partial')) {
      const totals = groups.map(group => group.coverage === 'partial' ? group.coverageInfo?.reportedTotal : group.targets.length);
      const total = totals.every(value => Number.isSafeInteger(value) && value >= 0) ? totals.reduce((sum, value) => sum + value, 0) : null;
      return `${historicalQuery(result) ? '当时' : '本次'}已读取 ${count} 项${total === null ? '' : `，OA 报告共 ${total} 项`}；尚未取全，仅供查看。请重新查询取得完整结果后办理。`;
    }
    const copy = count ? `${historicalQuery(result) ? '当时' : '本次'}查询返回 ${count} 项；具体办理状态见各事项。` : `${historicalQuery(result) ? '当时' : '本次'}查询返回 0 项待办。`;
    return copy + (historicalQuery(result) ? '选择窗口已到期，结果仅供回看；新办理请重新查询。' : '');
  };
  const pendingQueryWait = result => result.task?.summary?.preparation?.kind === 'oa_pending_query'
    && result.task.status === 'waiting_user' && !actionableTaskInteractions(result).length ? {
      label: '查询待继续',
      message: '本次查询尚未完成，请查看进度并按提示继续，或稍后重新查询。',
    } : null;
  const disclosure = (label, className) => {
    const root = element("details", className);
    const summary = element("summary");
    text(summary, label);
    const body = element("div");
    root.append(summary, body);
    return { root, summary, body, rows: new Map() };
  };
  function updateClock(node, result) {
    const copy = executionWaitMessage(result);
    node.hidden = !copy;
    text(node, copy);
    if (copy) clocks.set(node, result); else clocks.delete(node);
    if (!clocks.size && clockTimer !== null) {
      clockScope?.clearTimer(clockTimer); clockTimer = null;
    }
    if (clocks.size && clockTimer === null && getScope) {
      clockScope = getScope();
      clockScope.defer(() => { clocks.clear(); clockTimer = null; });
      clockTimer = clockScope.interval(() => {
        for (const [root, current] of clocks) {
          if (root.isConnected === false) { clocks.delete(root); continue; }
          text(root, executionWaitMessage(current));
        }
        if (!clocks.size) { clockScope.clearTimer(clockTimer); clockTimer = null; }
      }, 1000);
    }
  }
  function markBusinessProjection(result, root) {
    const execution = result.businessExecution, timing = result.businessTiming;
    if (execution?.actualPhase) markWorkspaceTiming("phase_rendered", {taskId:result.task.task_id,
      operationId:execution.operationId, requestId:execution.requestId, phase:execution.actualPhase, status:result.task.status});
    if (timing?.schemaVersion !== "agentbridge.business-timing.v1") return;
    root.dataset.businessTiming = JSON.stringify(timing);
    for (const item of timing.stages || []) {
      if (item.stage === "form_ready") markWorkspaceTiming("form_ready", {taskId:result.task.task_id, requestId:timing.requestId});
      if (item.stage === "decision_recorded") markWorkspaceTiming("decision_recorded", {taskId:result.task.task_id, operationId:timing.operationId, requestId:timing.requestId});
    }
    if (TERMINAL_TASK_STATES.has(result.task.status)) markWorkspaceTiming("result_rendered", {
      taskId:result.task.task_id, operationId:timing.operationId, requestId:timing.requestId, status:result.task.status});
  }

  const feedbackLabels = { useful: "有帮助", incorrect: "有错误", not_applicable: "不适用" };
  function feedbackModel(taskId) {
    if (!state.taskFeedback.has(taskId)) state.taskFeedback.set(taskId, {
      taskId, available: false, skill: null, rating: "", comment: "", open: false,
      pending: false, request: null, receipt: null, receiptNotice: "", error: "", views: new Set(),
    });
    return state.taskFeedback.get(taskId);
  }
  function createFeedbackView(taskId, submit = submitTaskFeedback) {
    const model = feedbackModel(taskId);
    const view = disclosure("反馈业务助手", "business-disclosure task-feedback");
    const identity = element("p", "task-feedback-identity");
    const form = element("form", "task-feedback-form");
    const choices = element("fieldset", "task-feedback-choices"), legend = element("legend");
    text(legend, "这次业务助手是否有帮助？"); choices.append(legend);
    const inputs = new Map(), id = ++feedbackViewId;
    for (const [value, label] of Object.entries(feedbackLabels)) {
      const wrapper = element("label"), input = element("input"), copy = element("span");
      input.type = "radio"; input.name = `task-feedback-${id}`; input.value = value; input.required = true;
      text(copy, label); wrapper.append(input, copy); choices.append(wrapper); inputs.set(value, input);
      input.addEventListener("change", () => {
        if (input.checked && !input.disabled) { model.rating = value; model.error = ""; renderFeedbackModel(model); }
      });
    }
    const commentLabel = element("label"), commentCopy = element("span"), comment = element("textarea");
    text(commentCopy, "补充说明（可选）"); comment.rows = 3; comment.maxLength = 1000;
    comment.placeholder = "例如：哪一步有帮助，或哪里需要改进。";
    commentLabel.append(commentCopy, comment);
    comment.addEventListener("input", () => { model.comment = comment.value; model.error = ""; renderFeedbackModel(model); });
    const save = element("button", "secondary"); save.type = "submit"; text(save, "保存评价");
    const status = element("p", "task-feedback-status"); status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
    const receipt = element("div", "task-feedback-receipt"), receiptTitle = element("strong"), receiptComment = element("p");
    receipt.append(receiptTitle, receiptComment);
    form.append(choices, commentLabel, save); view.body.append(identity, form, status, receipt);
    Object.assign(view, {identity, form, choices, inputs, comment, save, status, receipt, receiptTitle, receiptComment});
    view.root.addEventListener("toggle", () => {
      if (view.root.open === model.open) return;
      model.open = view.root.open; renderFeedbackModel(model);
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (model.pending || model.receipt || !model.available || !feedbackLabels[model.rating] ||
          model.comment.length > 1000 || typeof submit !== "function") return;
      model.request ||= {rating: model.rating, comment: model.comment, requestKey: makeFeedbackRequestKey()};
      model.pending = true; model.error = ""; renderFeedbackModel(model);
      try {
        const response = await submit(model.taskId, {...model.request});
        if (!response?.feedback?.receipt) throw new Error("评价回执暂未返回，请重试恢复本次评价。");
        model.receipt = response.feedback.receipt; model.available = false; model.request = null;
      } catch (error) {
        if (error.feedback?.receipt) {
          model.receipt = error.feedback.receipt; model.available = false; model.request = null;
          model.receiptNotice = "这次使用已有另一份评价，以下为已保存内容。";
        } else {
          model.error = error.message || "保存应答尚未确认，输入已保留，请重试恢复本次评价。";
          if ([400, 422].includes(error.status)) model.request = null;
        }
      } finally { model.pending = false; renderFeedbackModel(model); }
    });
    model.views.add(view);
    return view;
  }
  function renderFeedbackModel(model) {
    for (const view of model.views) {
      view.root.hidden = !model.available && !model.receipt;
      if (view.root.open !== model.open) view.root.open = model.open;
      const skill = model.skill;
      text(view.identity, skill ? `${skill.name} · 版本 ${skill.version} · ${skillProfileLabel(skill.profile, skill.conversation_mode)}` : "原任务绑定的业务助手");
      view.form.hidden = Boolean(model.receipt); view.receipt.hidden = !model.receipt;
      const locked = model.pending || Boolean(model.request) || Boolean(model.receipt) || !model.available;
      for (const [rating, input] of view.inputs) { input.checked = model.rating === rating; input.disabled = locked; }
      if (view.comment.value !== model.comment) view.comment.value = model.comment;
      view.comment.disabled = locked;
      view.save.disabled = model.pending || !model.available || !feedbackLabels[model.rating] || model.comment.length > 1000;
      text(view.save, model.pending ? "正在保存…" : model.request ? "重试保存评价" : "保存评价");
      text(view.status, model.receipt ? model.receiptNotice || "此评价已保存。" : model.error);
      view.status.className = `task-feedback-status${model.error && !model.receipt ? " error" : ""}`;
      if (model.receipt) {
        text(view.receiptTitle, `已保存评价 · ${feedbackLabels[model.receipt.rating] || "已记录"}`);
        text(view.receiptComment, model.receipt.comment || "未填写补充说明。");
      }
    }
  }
  function updateFeedback(view, result) {
    const model = feedbackModel(result.task.task_id);
    if (result.skill) model.skill = result.skill;
    model.available = Boolean(TERMINAL_TASK_STATES.has(result.task.status) && result.feedback?.available && result.skill && submitTaskFeedback);
    if (result.feedback?.receipt) {
      model.receipt = result.feedback.receipt; model.request = null; model.available = false;
    }
    renderFeedbackModel(model);
  }

  function updateFacts(view, entries) {
    const nodes = [];
    for (const [label, value] of entries.filter(([, value]) => value)) {
      let row = view.rows.get(label);
      if (!row) {
        row = [element("dt"), element("dd")];
        text(row[0], label);
        view.rows.set(label, row);
      }
      text(row[1], value);
      nodes.push(...row);
    }
    reconcileChildren(view.root, nodes);
    view.root.hidden = !nodes.length;
  }

  function loginRetryButton() {
    const button = element("button", "primary");
    button.type = "button";
    text(button, "重新登录 OA");
    button.hidden = true;
    button.addEventListener("click", async () => {
      const instance = button.dataset.loginInstance;
      if (!instance || button.disabled) return;
      button.disabled = true;
      try { await restartOaLogin(instance); } finally { button.disabled = false; }
    });
    return button;
  }

  function renderOaLogin(view, result, description) {
    const login = oaLoginPresentation(result);
    const instance = login && result.expiredOaLoginInstance;
    view.retryLogin.hidden = !instance || !restartOaLogin;
    view.retryLogin.dataset.loginInstance = instance || "";
    if (!login) return;
    text(view.title, login.title);
    text(view.status, login.label);
    text(description, login.message);
  }

  function createBusinessView(card, taskId) {
    const header = element("div", "application-card-header");
    const heading = element("div");
    const eyebrow = element("span", "application-card-eyebrow");
    text(eyebrow, "AGENTBRIDGE 应用卡");
    const title = element("strong", "application-card-title");
    heading.append(eyebrow, title);
    const status = element("span", "application-card-status");
    header.append(heading, status);
    const description = element("p", "application-card-copy");
    const wait = element("p", "application-card-copy business-wait");
    const facts = { root: element("dl", "application-card-facts"), rows: new Map() };
    const active = { root: element("div", "business-interactions"), rows: new Map() };
    const batch = disclosure("查看逐项结果", "business-disclosure batch-queue");
    const history = disclosure("办理记录", "business-disclosure interaction-history");
    const executionHistory = disclosure("查看历史执行观察", "business-disclosure execution-history");
    const feedback = createFeedbackView(taskId);
    const artifacts = element("div");
    const query = element("div");
    const oaHistoryPanel = element("section");
    const recoveryPanel = element("section");
    const remainingPanel = element('section');
    const actions = element("div", "application-card-actions");
    const progress = element("button", "secondary");
    progress.type = "button";
    text(progress, "查看进度");
    progress.addEventListener("click", async () => {
      if (await switchView("tasks") === false) return;
      loadTaskDetail(taskId);
    });
    const retryLogin = loginRetryButton();
    actions.append(retryLogin, progress);
    card.append(header, description, wait, facts.root, active.root, batch.root,
      history.root, executionHistory.root, artifacts, query, oaHistoryPanel, recoveryPanel,remainingPanel, feedback.root, actions);
    return { title, status, description, wait, facts, active, batch, history, executionHistory, artifacts, query, oaHistoryPanel, recoveryPanel,remainingPanel, feedback, progress, retryLogin };
  }

  function renderBatch(view, batch) {
    view.root.hidden = !batch;
    if (!batch) return;
    text(view.summary, `查看逐项结果（${batch.totalCount} 项）`);
    const nodes = [];
    for (const item of batch.items || []) {
      let row = view.rows.get(item.itemId);
      if (!row) {
        const root = element("div", "batch-item");
        const ordinal = element("span", "batch-item-ordinal");
        const copy = element("div", "batch-item-copy");
        const title = element("strong");
        const metadata = element("small");
        const result = element("span", "batch-item-result");
        copy.append(title, metadata);
        root.append(ordinal, copy, result);
        row = { root, ordinal, title, metadata, result };
        view.rows.set(item.itemId, row);
      }
      const current = item.ordinal === batch.currentOrdinal;
      row.root.className = `batch-item ${escapeClass(item.state)}${current ? " current" : ""}`;
      row.root.dataset.itemId = item.itemId;
      row.root.dataset.state = item.state;
      row.root.setAttribute("aria-label", `第 ${item.ordinal} 项${current ? "，当前事项" : ""}`);
      text(row.ordinal, item.ordinal);
      text(row.title, item.display?.title || `第 ${item.ordinal} 项`);
      text(row.metadata, [current ? "当前事项" : "", item.display?.sender, item.display?.date].filter(Boolean).join(" · "));
      // Per-item facts never inherit the parent task's unknown/failed state.
      text(row.result, batchItemStatusLabel(item.state));
      nodes.push(row.root);
    }
    reconcileChildren(view.body, nodes);
  }

  function renderInteractions(view, result, primaryInteractionId = null) {
    const nodes = [];
    const active = actionableTaskInteractions(result);
    for (const interaction of active) {
      let row = view.rows.get(interaction.interactionId);
      if (!row) {
        const root = element("section", "business-interaction");
        const title = element("strong");
        const status = element("span", "interaction-step-status");
        const copy = element("p");
        const action = element("a", "primary");
        action.target = "_blank";
        action.rel = "noopener noreferrer";
        root.append(title, status, copy, action);
        row = { root, title, status, copy, action };
        view.rows.set(interaction.interactionId, row);
      }
      row.root.dataset.interactionId = interaction.interactionId;
      text(row.title, interaction.title || interactionLabel(interaction.type));
      text(row.status, interactionStateLabel(interaction));
      text(row.copy, interaction.confirmation?.mode === "single" ?
        "请填写并核对本次事项，在可信页面一次确认提交；提交后将核对业务结果。" :
        interaction.message || "请在可信页面完成当前操作。");
      const url = interaction.state === "pending" && trustedInteractionUrl(interaction.presentation?.url);
      row.action.hidden = !url || interaction.interactionId === primaryInteractionId;
      if (url) row.action.href = url;
      else row.action.removeAttribute("href");
      text(row.action, interactionActionLabel(interaction.type, interaction.display));
      nodes.push(row.root);
    }
    reconcileChildren(view.root, nodes);
    view.root.hidden = !nodes.length;
    return active;
  }

  function renderHistory(view, result, active) {
    const activeIds = new Set(active.map(item => item.interactionId));
    const recordedInputs = new Set(taskInteractions(result).filter(item => item.type === "business_input" &&
      item.state === "completed" && item.confirmation?.mode === "single" && item.confirmation.state === "recorded")
      .map(item => item.interactionId));
    const items = taskInteractions(result).filter(item => !activeIds.has(item.interactionId) &&
      !(item.type === "execution_authorization" && item.state === "completed" &&
        item.confirmation?.mode === "single" && item.confirmation.state === "recorded" &&
        recordedInputs.has(item.confirmation.sourceInteractionId)));
    const hasMore = result.interactionsHasMore === true;
    text(view.summary, `办理记录（${items.length}${hasMore ? '，部分' : ''}）`);
    view.root.hidden = !items.length && !hasMore;
    const nodes = [];
    if (hasMore) {
      view.limitNotice ||= element('p', 'application-card-copy interaction-history-limit');
      const limit = Number.isSafeInteger(result.interactionHistoryLimit) && result.interactionHistoryLimit > 0
        ? result.interactionHistoryLimit : 100;
      text(view.limitNotice, `仅显示前 ${limit} 条交互中的办理记录，其余历史未在此页全部显示；当前办理入口单独保留。`);
      nodes.push(view.limitNotice);
    }
    for (const interaction of items) {
      let row = view.rows.get(interaction.interactionId);
      if (!row) {
        const root = element("div", "interaction-record");
        const title = element("strong");
        const status = element("span", "interaction-step-status");
        const copy = element("p");
        root.append(title, status, copy);
        row = { root, title, status, copy };
        view.rows.set(interaction.interactionId, row);
      }
      text(row.title, interaction.title || interactionLabel(interaction.type));
      text(row.status, interactionStateLabel(interaction));
      const completed = completedInteractionPresentation(interaction);
      text(row.copy, completed?.message || "此记录仅供查看；请按当前事项及任务结果继续办理。");
      nodes.push(row.root);
    }
    reconcileChildren(view.body, nodes);
  }

  function renderExecutionHistory(view, result) {
    const execution = businessExecutionPresentation(result), recovered = oaRecoveryPresentation(result);
    const copy = recovered && (recovered.completed || recovered.recoveryTaskId)
      ? `首次尝试：${statusLabel(result.task.status)}。${execution?.message || ""}${execution?.submission ? ` ${execution.submission}。` : ""}`
      : execution?.historicalSubmission ? `完成核验前的提交观察：${execution.historicalSubmission}。最终结论以当前业务核验结果为准。` : "";
    view.root.hidden = !copy;
    text(view.body, copy);
  }

  function updateArtifacts(view, result, compact) {
    const signature = JSON.stringify(result.artifacts || []);
    if (signature === view.artifactSignature) return;
    view.artifactSignature = signature;
    view.artifacts.replaceChildren();
    appendArtifactList(view.artifacts, result.artifacts, {compact, taskId:result.task.task_id});
  }

  function upsertTaskCard(result, { render = true } = {}) {
    const task = result?.task;
    if (!task?.task_id) return;
    const batchId = result.batch?.batchId || task.summary?.batch?.batchId;
    const cardKey = batchId ? `${task.task_id}:batch:${batchId}` : `${task.task_id}:summary`;
    upsertTaskCardVariant(result, cardKey);
    if (render) renderChatTimeline();
    if (render) scrollChat();
  }

  function upsertTaskCardVariant(result, cardKey) {
    const task = result?.task;
    if (!task?.task_id) return false;
    const container = $("#chat-messages");
    const nearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 120;
    let card = state.taskCards.get(cardKey);
    if (!card) {
      // A just-created task can acquire a batch identity without replacing its DOM.
      const previous = [...state.taskCards].find(([, node]) => node.dataset.taskId === task.task_id);
      if (previous) {
        const [oldKey, node] = previous;
        const oldView = views.get(node);
        if (oldView && Number(task.version) < oldView.version) return false;
        card = node;
        state.taskCards.delete(oldKey);
        const meta = state.taskCardMeta.get(oldKey);
        if (meta) state.taskCardMeta.set(cardKey, meta);
        state.taskCardMeta.delete(oldKey);
      } else {
        card = element("article", "message assistant application-card");
        card.dataset.taskId = task.task_id;
      }
      state.taskCards.set(cardKey, card);
    }
    let view = views.get(card);
    if (!view) {
      view = createBusinessView(card, task.task_id);
      views.set(card, view);
    }
    if (Number.isFinite(view.version) && Number(task.version) < view.version) return false;
    const focused = document.activeElement;
    const focusWasInside = focused && card.contains(focused);
    view.version = Number(task.version);
    card.dataset.renderedAt = String(Date.now());
    card.dataset.renderedVersion = String(task.version);
    card.dataset.preparationPending = String(task.summary?.preparation?.state === "pending" && ["active","running","waiting_user"].includes(task.status));
    card.dataset.sourceUpdatedAt = task.updated_at || "";
    markWorkspaceTiming("card_rendered", {taskId:task.task_id, version:Number(task.version), status:task.status});
    markBusinessProjection(result, card);
    updateClock(view.wait, result);
    const previousMeta = state.taskCardMeta.get(cardKey) || state.taskCardMeta.get(`${task.task_id}:summary`);
    const timelineMeta = {...previousMeta, createdAt:task.created_at || previousMeta?.createdAt,
      sequence:previousMeta?.sequence || 0};
    state.taskCardMeta.set(cardKey, timelineMeta);
    setTimelineNode(card, {key:`task:${cardKey}`, createdAt:timelineMeta.createdAt || task.created_at, order:timelineMeta.sequence || 0});
    const active = actionableTaskInteractions(result);
    const cardStatus = businessExecutionPresentation(result)?.running ? "running" : task.status || taskCardStatusForInteraction(active[0]?.state, "active");
    const queryGroup = task.summary?.workspaceQueryGroup;
    const queryTool = ["database_capabilities", "database_execute"].includes(queryGroup?.toolName);
    const legacyQuery = !queryGroup && ["独立数据库能力目录", "执行独立数据库查询与分析"].includes(task.title);
    const canGroup = (queryTool || legacyQuery) && !taskInteractions(result).length &&
      !result.artifacts?.length && !result.plan && !task.summary?.batch;
    card.dataset.queryScope = canGroup ? `${task.agent_host || ""}|${task.origin_endpoint_id || ""}|${task.active_conversation_ref || ""}` : "";
    card.dataset.queryTurn = canGroup ? queryGroup?.turnRef || "" : "";
    card.dataset.queryStatus = cardStatus;
    card.className = `message assistant application-card ${escapeClass(cardStatus)}`;
    text(view.title, displayTaskTitle(taskResultTitle(result)));
    view.status.className = `application-card-status ${escapeClass(cardStatus)}`;
    const failure = taskPlanFailurePresentation(result.plan);
    const oaQuery = task.title === "List Pending OA Workflows" || task.summary?.preparation?.kind === "oa_pending_query" ||
      Boolean(result.actionableResults?.length);
    card.dataset.oaQueryScope = oaQuery ? `${task.agent_host || ""}|${task.origin_endpoint_id || ""}|${task.active_conversation_ref || ""}` : "";
    const oldSources = result.actionableResults || [];
    card.dataset.oaArchiveable = String(oaQuery && cardStatus === "succeeded" && !active.length && oldSources.length > 0 &&
      oldSources.every(group => Date.parse(group.expiresAt) <= Date.now() && !(group.targets || []).some(target =>
        target.preparation && !["succeeded","completed","verified_complete","failed","outcome_unknown","canceled","expired","superseded","skipped"].includes(target.preparation.state))));
    const recovered = oaRecoveryPresentation(result);
    const historyQuery = oaHistoryPresentation(result.oaHistoryQuery);
    const historyGroupSafe = historyQuery && task.status === "succeeded" && !failure
      && !taskInteractions(result).length && !result.artifacts?.length && !result.artifactsHasMore
      && !result.batch && !task.summary?.batch && !result.actionableResults?.length && !result.businessExecution;
    card.dataset.oaHistoryQueryId = historyGroupSafe ? result.oaHistoryQuery.query_id : "";
    // Query identity already includes the OA session/principal binding. Task
    // host/turn can differ between the first plan and its governed continuations.
    card.dataset.oaHistoryScope = historyGroupSafe ? state.account?.accountId || state.account?.userSubject
      || state.account?.account_id || state.account?.user_subject || "current-account" : "";
    card.dataset.oaHistoryFoldable = String(Boolean(historyGroupSafe && result.oaHistoryGrouping?.eligible === true
      && result.oaHistoryGrouping.queryId === result.oaHistoryQuery.query_id));
    const queryWait = pendingQueryWait(result);
    if (recovered?.completed) {
      card.className = "message assistant application-card succeeded";
      view.status.className = "application-card-status succeeded";
    }
    text(view.status, result.preparationHealth?.label || recovered?.label || failure?.label || queryWait?.label || (oaQuery && cardStatus === "succeeded" ?
      historicalQuery(result) ? "历史查询" : result.actionableResults?.some(group => group.coverage === 'partial') ? "未取全" : "已查询" : statusLabel(cardStatus)));
    const scopedQueryCopy=remainingQueryCopy(result);
    if (oaQuery) text(view.title, scopedQueryCopy ? '原批次剩余事项查询' : "OA 待办查询");
    const execution = businessExecutionPresentation(result);
    const statusCopy = oaQuery && cardStatus === "succeeded" ?
      queryResultCopy(result) || "查询已完成，请查看本次查询结果。" : taskCardStatusMessage(cardStatus, task.summary, result.batch);
    text(view.description, result.preparationHealth?.message || recovered?.message || workLogExpiryMessage(result) || failure?.message || queryWait?.message || scopedQueryCopy || (execution?.message ?
      task.summary?.batch ? `${statusCopy} ${execution.message}` : execution.message : statusCopy));
    if (historyQuery) {
      text(view.title, historyQuery.title); text(view.status, historyQuery.label); text(view.description, historyQuery.message);
    }
    renderOaLogin(view, result, view.description);
    const current = active[0] || result.interaction;
    updateFacts(view.facts, [["宿主", task.host_name], ["系统", current?.display?.systemName], ["影响", current?.display?.effect],
      ["办理阶段", recovered?.label || execution?.phase], ["最近核验", recovered?.observedAt ? formatTime(recovered.observedAt) : execution?.observedAt ? formatTime(execution.observedAt) : null],
      ["计划进度", result.plan ? taskPlanProgress(result.plan) : null]]);
    renderInteractions(view.active, result);
    renderBatch(view.batch, result.batch);
    renderHistory(view.history, result, active);
    renderExecutionHistory(view.executionHistory, result);
    updateArtifacts(view, result, true);
    text(view.progress, recovered?.completed || cardStatus === "succeeded" ? "查看办理结果" : cardStatus === "outcome_unknown" ? "查看核验详情" : result.artifactsHasMore ? "查看全部文件与进度" : "查看进度");
    updateFeedback(view.feedback, result);
    actionable.render(view.query, historyQuery ? [] : result.actionableResults);
    if (historyQuery) view.query.hidden = true;
    oaHistory.render(view.oaHistoryPanel, result, presentation => {
      if (!presentation) return;
      text(view.title, presentation.title); text(view.status, presentation.label); text(view.description, presentation.message);
      view.status.className = `application-card-status ${presentation.statusClass}`;
      updateHistoryTaskRow(task.task_id, presentation);
      text(view.progress, "查看查询结果"); view.query.hidden = true;
    });
    if (historyQuery) text(view.progress, "查看查询结果");
    recovery.render(view.recoveryPanel, result);
    remaining.render(view.remainingPanel,result);
    if (focusWasInside && !card.contains(focused)) view.progress.focus({preventScroll:true});
    return nearBottom;
  }

  function renderTasks() {
    const list = $("#task-list");
    const top = list.scrollTop;
    list.replaceChildren();
    taskListRows.clear();
    if (state.tasks.length === 0) {
      list.append(emptyState("没有符合条件的任务"));
      return;
    }
    state.tasks.forEach((task) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = `task-row ${task.task_id === state.selectedTaskId ? "active" : ""}`;
      const bar = element("span", `task-status-bar ${escapeClass(task.status)}`), copy = element("span");
      const title = element("span", "task-title"), meta = element("span", "task-meta");
      const status = element("span"), time = element("span");
      text(title, displayTaskTitle(task.title)); text(status, statusLabel(task.status)); text(time, [task.host_name, formatTime(task.updated_at)].filter(Boolean).join(" · "));
      meta.append(status, time); copy.append(title, meta); button.append(bar, copy);
      taskListRows.set(task.task_id, {bar, status});
      const history = state.oaHistoryQueries?.get(task.task_id);
      updateHistoryTaskRow(task.task_id, oaHistoryPresentation(history?.projection || history?.failureProjection));
      button.addEventListener("click", () => loadTaskDetail(task.task_id));
      list.append(button);
    });
    list.scrollTop = top;
  }

  function renderTaskDetail(result, source) {
    const task = result.task;
    const detail = $("#task-detail");
    let view = detailViews.get(detail);
    if (!view || view.taskId !== task.task_id || view.heading.parentNode !== detail) {
      view?.comparison?.disposeCheck?.();
      if (view?.feedback) state.taskFeedback.get(view.taskId)?.views.delete(view.feedback);
      if (view?.recoveryPanel) recovery.detach(view.recoveryPanel);
      if (view?.remainingPanel) remaining.detach(view.remainingPanel);
      if (view?.oaHistoryPanel) oaHistory.detach(view.oaHistoryPanel);
      detail.replaceChildren();
      const heading = element("div", "detail-heading");
      const back = element("button", "icon-command mobile-detail-back");
      back.type = "button";
      back.setAttribute("aria-label", "返回任务列表");
      back.title = "返回任务列表";
      text(back, "←");
      back.addEventListener("click", () => detail.classList.add("mobile-empty"));
      const copy = element("div");
      const status = element("p", "eyebrow");
      const title = element("h2");
      copy.append(status, title);
      const actions = element("div", "detail-heading-actions");
      const retryLogin = loginRetryButton();
      actions.append(retryLogin);
      const resume = element("button", "primary");
      resume.type = "button";
      text(resume, "查看进度");
      resume.addEventListener("click", async () => {
        if (resume.disabled) return;
        const action = view.primaryAction;
        if (action?.kind === "probe") {
          resume.disabled = true;
          try { await recovery.probe(view.taskId); }
          finally { resume.disabled = view.primaryAction?.kind === "unavailable"; }
          return;
        }
        if (action?.kind === "open_task") {
          if (await switchView("tasks") === false) return;
          return loadTaskDetail(action.taskId);
        }
        if (!["progress", "result"].includes(action?.kind)) return;
        const target = action.kind === "progress" && !view.active.root.hidden ? view.active.root
          : view.historyQuery ? view.oaHistoryPanel : view.outcomeNotice;
        target.setAttribute("tabindex", "-1");
        target.scrollIntoView?.({block:"nearest"}); target.focus({preventScroll:true});
      });
      const resumeLink = element("a", "primary");
      resumeLink.target = "_blank"; resumeLink.rel = "noopener noreferrer";
      resumeLink.addEventListener("click", () => markWorkspaceTiming("form_opened", {taskId:view.taskId}));
      const queryAction = element("button", "secondary"); queryAction.type = "button";
      text(queryAction, "只读查询 OA 待办");
      queryAction.addEventListener("click", async () => {
        if (queryAction.disabled) return;
        if (!view.readOnlyQuery || typeof refreshQuery !== "function") return;
        view.queryPending = true;
        queryAction.disabled = true;
        view.queryRequestKey ||= makeFeedbackRequestKey();
        text(view.outcomeNotice, "正在发起只读查询，本次不会重新提交原事项。");
        try {
          const receipt = await refreshQuery({requestKey: view.queryRequestKey});
          view.queryRequestKey = null;
          text(view.outcomeNotice, "已发起只读查询。原提交结果仍待核对；查询待办不等于确认办理成功。请查看最新查询卡。");
          if (state.conversation?.capabilities?.unified && receipt?.taskId) {
            if (state.selectedTaskId === view.taskId) await loadTaskDetail(receipt.taskId);
          } else if (typeof switchView === "function") await switchView("chat");
        } catch {
          text(view.outcomeNotice, "只读查询的受理状态尚未确认，请重试恢复本次查询；不要重新提交原事项。");
        } finally {
          view.queryPending = false;
          queryAction.disabled = !view.readOnlyQuery;
        }
      });
      const sharedResume = element("button", "secondary");
      sharedResume.type = "button";
      text(sharedResume, "继续原任务");
      sharedResume.addEventListener("click", () => {
        if (!sharedResume.hidden && (view.source || canContinueSharedTask(state.conversation, view.task))) {
          return continueTask(view.task, sharedResume, view.source);
        }
      });
      actions.append(resume, resumeLink, sharedResume, queryAction);
      heading.append(back, copy, actions);
      const facts = {root:element("dl", "detail-grid"), rows:new Map()};
      const outcomeNotice = element("p", "application-card-copy");
      outcomeNotice.setAttribute("role", "status");
      const wait = element("p", "application-card-copy business-wait");
      const plan = element("div");
      const active = {root:element("div", "business-interactions"), rows:new Map()};
      const batch = disclosure("查看逐项结果", "business-disclosure batch-queue");
      const history = disclosure("办理记录", "business-disclosure interaction-history");
      const executionHistory = disclosure("查看历史执行观察", "business-disclosure execution-history");
      const artifacts = element("div");
      const query = element("div");
      const oaHistoryPanel = element("section");
      const recoveryPanel = element("section");
      const remainingPanel = element('section');
      const feedback = createFeedbackView(task.task_id);
      const timeline = {root:element("div", "timeline"), rows:new Map()};
      const comparison = element("section");
      detail.append(heading, facts.root, outcomeNotice, wait, comparison, plan, active.root, batch.root, history.root, executionHistory.root, artifacts, query, oaHistoryPanel, recoveryPanel,remainingPanel, feedback.root, timeline.root);
      view = {taskId:task.task_id, heading, title, comparison, status, retryLogin, resume, resumeLink, sharedResume, queryAction, facts, outcomeNotice, wait, plan, active, batch, history, executionHistory, artifacts, query, oaHistoryPanel, recoveryPanel,remainingPanel, feedback, timeline};
      detailViews.set(detail, view);
      detail.dataset.taskId = task.task_id;
    }
    if (Number.isFinite(view.version) && Number(task.version) < view.version) return;
    const focused = document.activeElement;
    const focusWasInside = focused && detail.contains(focused);
    view.version = Number(task.version);
    view.task = task;
    markBusinessProjection(result, detail);
    updateClock(view.wait, result);
    const execution = businessExecutionPresentation(result);
    const recovered = oaRecoveryPresentation(result);
    const expired = oaExpiredPresentation(result);
    const historyQuery = oaHistoryPresentation(result.oaHistoryQuery);
    const queryWait = pendingQueryWait(result);
    const primaryAction = taskPrimaryAction(result);
    view.historyQuery = Boolean(historyQuery);
    if (historyQuery && ["result", "progress"].includes(primaryAction.kind)) primaryAction.label = "查看查询结果";
    view.primaryAction = primaryAction;
    text(view.title, displayTaskTitle(taskResultTitle(result)));
    text(view.status, result.preparationHealth?.label || recovered?.label || queryWait?.label ||
      (task.status === 'succeeded' && historicalQuery(result) ? '历史查询' : task.status === 'succeeded' && result.actionableResults?.some(group => group.coverage === 'partial') ? '未取全' : statusLabel(execution?.running ? "running" : task.status)));
    view.readOnlyQuery = execution?.readOnlyQuery === true;
    view.resume.hidden = primaryAction.kind === "form";
    view.source = source?.taskId === view.taskId ? source : null;
    view.sharedResume.hidden = !continueTask || !(view.source || canContinueSharedTask(state.conversation, task));
    text(view.sharedResume, view.source?.kind === "candidate" ? "接入当前会话" :
      view.source?.kind === "existing" ? "回到原会话" : "继续原任务");
    text(view.resume, primaryAction.label);
    view.resume.disabled = primaryAction.kind === "unavailable" || primaryAction.kind === "probe" && typeof probeRecovery !== "function";
    view.resumeLink.hidden = primaryAction.kind !== "form";
    text(view.resumeLink, primaryAction.kind === "form" ? primaryAction.label : "");
    if (primaryAction.kind === "form") view.resumeLink.href = primaryAction.url;
    else view.resumeLink.removeAttribute("href");
    // A shared pending list has its own selection code. The private selection
    // endpoint would create a different task outside this conversation.
    const sharedQuery = linkedTask(state.conversation, task.task_id)?.kind === "query";
    view.queryAction.hidden = sharedQuery || !view.readOnlyQuery || Boolean(recovered?.completed);
    view.queryAction.disabled = Boolean(view.queryPending) || !view.readOnlyQuery || typeof refreshQuery !== "function";
    if (!view.queryRequestKey) text(view.outcomeNotice, result.preparationHealth?.message || recovered?.message || expired?.message || workLogExpiryMessage(result) || queryWait?.message || remainingQueryCopy(result) || queryResultCopy(result) || execution?.message || taskCardStatusMessage(task.status, task.summary, result.batch));
    if (sharedQuery && task.status === "succeeded" && !historicalQuery(result) &&
        result.actionableResults?.some(group => group.coverage === "complete" && group.targets.length)) {
      text(view.outcomeNotice, queryResultCopy(result) + "请回到共享会话，按原清单中的编号选择待办。");
    }
    if (historyQuery) {
      text(view.title, historyQuery.title); text(view.status, historyQuery.label); text(view.outcomeNotice, historyQuery.message);
      view.queryAction.hidden = true;
    }
    renderOaLogin(view, result, view.outcomeNotice);
    updateFacts(view.facts, [[task.summary?.batch ? "第 1 项后续" : "事项后续", expired?.outcome],
      ["核对依据", expired?.basis], [expired?.timeLabel, expired?.time],
      ["来源", task.host_name || task.agent_host], ["创建时间", formatTime(task.created_at)],
      ["更新时间", formatTime(task.updated_at)], ["业务助手", result.skill
        ? `${result.skill.name} · ${skillProfileLabel(result.skill.profile)} · ${result.skill.version}${result.skill.revoked ? "（已撤销）" : ""}` : "未关联 Skill"],
      ["办理阶段", recovered?.label || execution?.phase], ["提交观察", recovered?.completed || recovered?.recoveryTaskId ? null : execution?.submission],
      ["最近核验", recovered?.observedAt ? formatTime(recovered.observedAt) : execution?.observedAt ? formatTime(execution.observedAt) : null],
      ["状态记录更新", execution?.updatedAt ? formatTime(execution.updatedAt) : null],
      ["批量结果", task.summary?.batch ? taskCardStatusMessage(task.status, task.summary, result.batch) : null]]);
    const planSignature = JSON.stringify(result.plan || null);
    if (planSignature !== view.planSignature) {
      view.planSignature = planSignature;
      view.plan.replaceChildren();
      if (result.plan) view.plan.append(renderTaskPlan(result.plan));
    }
    const active = renderInteractions(view.active, result, primaryAction.kind === "form" ? primaryAction.interactionId : null);
    renderBatch(view.batch, result.batch);
    renderHistory(view.history, result, active);
    renderExecutionHistory(view.executionHistory, result);
    updateArtifacts(view, result, false);
    updateFeedback(view.feedback, result);
    actionable.render(view.query, historyQuery || sharedQuery ? [] : result.actionableResults);
    if (historyQuery) view.query.hidden = true;
    oaHistory.render(view.oaHistoryPanel, result, presentation => {
      if (!presentation) return;
      text(view.title, presentation.title); text(view.status, presentation.label); text(view.outcomeNotice, presentation.message);
      updateHistoryTaskRow(task.task_id, presentation);
      view.historyQuery = true; view.query.hidden = true; view.queryAction.hidden = true;
      if (["progress", "result"].includes(view.primaryAction?.kind)) {
        view.primaryAction.label = "查看查询结果"; text(view.resume, view.primaryAction.label);
      }
    });
    recovery.render(view.recoveryPanel, result);
    remaining.render(view.remainingPanel,result);
    renderWorkLogComparison({document, panel:view.comparison, result, compare:compareWorkLog, getViewScope});
    const nodes = [];
    for (const event of [...(result.events || [])].reverse()) {
      const key = event.event_id || `${event.event_type}:${event.created_at}`;
      let row = view.timeline.rows.get(key);
      if (!row) {
        const root = element("div", "timeline-item");
        const dot = element("span", "timeline-dot");
        const copy = element("div", "timeline-copy");
        const title = element("strong");
        const time = element("time");
        copy.append(title, time);
        root.append(dot, copy);
        row = {root, title, time};
        view.timeline.rows.set(key, row);
      }
      text(row.title, historyQuery && event.event_type === "task.completed" ? "只读调用已结束" : eventLabel(event.event_type));
      text(row.time, formatTime(event.created_at));
      nodes.push(row.root);
    }
    reconcileChildren(view.timeline.root, nodes);
    if (focusWasInside && !detail.contains(focused)) view.resume.focus({preventScroll:true});
  }

  function appendSkillFeedback(card, event) {
    if (event.feedback && submitSkillFeedback) {
      const key = `skill-load:${event.event_id}`;
      const view = createFeedbackView(key, (_key, payload) => submitSkillFeedback(event.event_id, payload));
      text(view.summary, '评价这次使用');
      const model = feedbackModel(key);
      model.skill = {name: event.name, version: event.version, profile: event.profile, conversation_mode: event.conversation_mode};
      model.available = Boolean(event.feedback.available);
      model.receipt = event.feedback.receipt || model.receipt;
      if (model.receipt) {model.available = false; model.request = null;}
      renderFeedbackModel(model);
      card.append(view.root);
      return () => {
        model.views.delete(view);
        if (!model.views.size && !model.pending) state.taskFeedback.delete(key);
      };
    }
  }

  function renderSkillCard(event) {
    const card = document.createElement("article");
    card.className = "skill-activity-card";
    const heading = document.createElement("strong");
    heading.textContent = `业务助手 · ${event.name}`;
    const status = document.createElement("span");
    status.className = "skill-activity-status";
    status.textContent = event.status === "succeeded" ? "已加载" : "加载失败";
    const description = document.createElement("p");
    description.textContent = event.status === "succeeded"
      ? `${skillProfileLabel(event.profile)} · 版本 ${event.version}。${event.loaded_resources?.length ? `主说明及必读资料已加载（${event.loaded_resources.length} 个文件）` : "已加载处理规则"}，业务执行结果请查看后续任务。`
      : (event.message || "助手未能加载，本次不能视为已使用该助手。");
    const time = document.createElement("small");
    time.textContent = formatTime(event.created_at);
    card.append(heading, status, description, time);
    const note = document.createElement("p");
    card.append(note);
    const whole = document.createElement("p");
    card.append(whole);
    card.updateLastRead = (read, round) => {
      whole.hidden = !round;
      whole.textContent = "";
      if (round) {
        const state = {
          complete: "已取全匹配记录", empty: "未匹配到记录", partial: "未读完",
          invalid: "读取失效，无法核实完整范围", unknown: "结果待核实"
        }[round.coverage] || "结果待核实";
        const type = round.capability === "database.comments.analyze" ? "评论" : "日志";
        const count = Number.isInteger(round.matching) ? round.matching : "未知";
        whole.textContent = "本轮" + type + " · " + state + " · 已核实 " + round.returned + " / 匹配 " + count
          + " 条 · " + round.pages + " 页，续读 " + round.fragments + " 次。多次读取不代表同一时点。";
      }
      note.hidden = !read;
      if (!read) { note.textContent = ""; return; }
      const period = read.start_date && read.end_date_exclusive
        ? `${read.start_date} 至 ${read.end_date_exclusive}（不含）` : "本次筛选";
      const coverage = {empty:"未匹配到记录", complete:"本页已取全匹配记录", partial:"仅能核实部分内容"}[read.coverage];
      note.textContent = `最近一次读取 · ${period} · 本页 ${read.returned} / 匹配 ${read.matching} 条。${coverage || "覆盖范围待核实"}。读取范围不代表分析结论已经核实。`;
    };
    card.updateLastRead(event.last_read, event.read_summary);
    appendSkillFeedback(card, event);
    setTimelineNode(card, {key: `skill:${event.event_id}`, createdAt: event.created_at});
    return card;
  }

  function addDetail(list, term, value) {
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = term;
    dd.textContent = value || "—";
    list.append(dt, dd);
  }

  return { upsertTaskCard, upsertTaskCardVariant, renderTasks, renderTaskDetail, renderSkillCard, appendSkillFeedback, addDetail,
    retireTaskCardControllers: taskId => oaHistory.retire(taskId),
    resetTaskCardControllers: () => {
      recovery.reset();remaining.reset();actionable.reset();oaHistory.reset();clocks.clear();taskListRows.clear();
      if (clockTimer !== null) clockScope?.clearTimer(clockTimer);
      clockTimer = null;
    } };
}

import { loadTelegramLinks } from "./workspace_telegram.mjs";
import { historyPresentation, loadHistoryPage, applyHistoryPage, appendMessageImages, timelineEntryMedia } from "./workspace_history.mjs";
import { createHistoryAutoload, restoreHistoryAnchor } from "./workspace_history_autoload.mjs";
import { createLifecycle, isCancellation } from "./workspace_lifecycle.mjs";
import { createWorkspaceRequests, workspaceViewPath } from "./workspace_request.mjs";
import { createResultView, formatTime, parseTimestampMilliseconds, textHash, historyMessageKey, endpointType } from "./workspace_results.mjs";
import { createTaskCards } from "./workspace_cards.mjs";
import { createChatProgress } from "./workspace_progress.mjs";
import { createChatStream } from "./workspace_stream.mjs";
import { createComposer } from "./workspace_forms.mjs";
import { createConversations, conversationSelection, publicCommand } from "./workspace_conversations.mjs";
import { createPersonalMethods } from "./workspace_personal_methods.mjs";
import { createSkillPicker, createSkillLibrary } from "./workspace_skill_choice.mjs";
import { createSkillForms, profileLabel } from "./workspace_skills.mjs";
import { renderSkillTrialStatus } from "./workspace_skill_trial.mjs";
import { reconcileChildren } from "./workspace_dom.mjs";
import { replyHostLabel } from "./workspace_hosts.mjs";
import { markWorkspaceTiming, clearWorkspaceTimings, configureClientDiagnostics, reportClientDiagnostic } from "./workspace_performance.mjs";
import { createProjectionQueue, createProjectionOrder, applyCurrentSnapshot, enqueueActionableSources } from "./workspace_projection.mjs";
import { createWorkspaceViewState, createReadingScroll, createPreparationHandoff, timelineNodeMatchesKey } from './workspace_navigation.mjs';
import { createNotifications } from './workspace_notifications.mjs';
import { createToday } from './workspace_today.mjs';
import { createTaskSearch } from './workspace_task_search.mjs';
import { createBusinessWatches } from './workspace_watches.mjs';
import { createDailyDigestSettings } from './workspace_daily_digest.mjs';

const state = {
  account: null,
  hostChanging: null,
  activeView: "chat",
  taskPanel: "records",
  tasks: [],
  selectedTaskId: null,
  taskDetailRequest: 0,
  enrollmentTimer: null,
  chatTimer: null,
  taskListTimer: null,
  eventSource: null,
  timelineReconnectTimer: null,
  timelineReconcileTimer: null,
  timelineReconcileActive: false,
  gatewayStatusTimer: null,
  gatewayStatusPolling: false,
  gatewayStatusCheckActive: false,
  clientVersionTimer: null,
  clientVersionCheckActive: false,
  timelineCursor: 0,
  currentLoaded: false,
  timelineReconnectFailures: 0,
  chatTimelineOldestSequence: 0,
  chatTimelineHasOlder: false,
  chatTimelineLoadingOlder: false,
  historyLoading: false,
  unifiedHistory: false,
  historyCursor: null,
  historyHasMore: true,
  historyError: "",
  historyRestoring: false,
  legacyHistoryLoaded: false,
  legacyHistoryLoading: false,
  taskHistoryCursor: null,
  taskHistoryHasMore: true,
  taskHistoryLoading: false,
  liveMessages: new Map(),
  activeStreams: new Map(),
  historyMessages: new Map(),
  localMessages: new Map(),
  syncedMessages: new Map(),
  taskCards: new Map(),
  taskFeedback: new Map(),
  skillCards: new Map(),
  recentSkillEvents: [],
  skillHistoryRead: null,
  taskCardMeta: new Map(),
  queryGroupOpen: new Map(),
  taskSyncTimers: new Map(),
  toasts: new Map(),
  composerAttachments: [],
  composerSkillTrial: null,
  composerSkillChoice: null,
};

let historyControls = null;
let historyAutoload = null;

const GATEWAY_STATUS_ONLINE_POLL_MS = 30000;
const GATEWAY_STATUS_OFFLINE_POLL_MS = 5000;
const CLIENT_VERSION =
  document.querySelector('meta[name="agentbridge-workspace-version"]')
    ?.content || "";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

const lifecycle = createLifecycle();
let sessionScope = lifecycle.scope();
let viewScope = sessionScope.child();
let readingScroll = null;
let initialReading = null;
let viewStorage; try { viewStorage = window.sessionStorage; } catch {}
const viewState = createWorkspaceViewState({
  storage: viewStorage,
  getAccountId: () => state.account?.accountId,
  getHostId: () => state.conversation?.activeId
    ? "shared:" + state.conversation.activeId + ":" +
      (state.conversation.conversations?.find(c => c.id === state.conversation.activeId)?.epoch ?? state.conversation.epoch ?? 0)
    : state.hostChoices?.default_instance_id || null,
});
const preparationHandoff = createPreparationHandoff({getScope:() => sessionScope,
  read:(taskId,scope) => scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}`),
  navigate:url => { if (readingScroll) viewState.saveReading(readingScroll.snapshot()); window.location.assign(url); },
  openResult:async taskId => { if (await switchView('tasks') !== false) await loadTaskDetail(taskId); },
});
const { api, fetchChatStreamResponse } = createWorkspaceRequests({
  document, getScope: () => sessionScope, getPage:()=>state.webPage, getViewInstance: () => state.hostChoices?.default_instance_id,
  addLiveProgress: (...args) => addLiveProgress(...args),
});
configureClientDiagnostics((payload) => {
  if (!state.account) return;
  return api("/api/client-diagnostics", {
    method: "POST",
    csrf: true,
    timeoutMs: 5000,
    body: payload,
  });
});
const conversations = createConversations({
  document, $, state, api, getScope: () => sessionScope, messageElement, scrollChat, toast,
  saveReading: () => { if (readingScroll) viewState.saveReading(readingScroll.snapshot()); },
  restoreReading: () => {
    const saved = viewState.reading();
    if (saved && readingScroll) readingScroll.restore(saved);
    else scrollChat(true);
  },
  switchView, loadTaskDetail, executeChatMessage,
  resetComposer:()=>{clearComposerAttachments();skillPicker.clear();},
  alignHost:()=>{if (state.hostChoices) showHostChoices(state.hostChoices);},
  restoreComposer:choice=>{renderComposerAttachments();if(choice) void skillPicker.expand(choice);},
  reload: switching => switching ? enterWorkspace(state.account) : reloadHostWorkspace(),
});
const { renderMarkdown, groupQueryCards, restoreHistoryCardState, resetHistoryGroups, renderTaskPlan, appendArtifactList } =
  createResultView({ document, state, reissueArtifact,
    openTask:async taskId => { if (await switchView("tasks") !== false) await loadTaskDetail(taskId); },
    timers:{setTimeout:(fn,ms)=>sessionScope.timeout(fn,ms),clearTimeout:id=>lifecycle.clearTimer(id)} });
const { ensureLiveMessage, adoptLiveMessage, handleChatProgress, addLiveProgress,
  handleChatDelta, restoreActiveDispatches } = createChatProgress({
  document, state, $, scrollChat, scheduleChatRefresh, renderMarkdown, attachDispatchCancel,
});
const { consumeChatStream } = createChatStream({
  state, getScope: () => sessionScope, fetchChatStreamResponse, adoptLiveMessage,
  addLiveProgress, ensureLiveMessage, handleChatProgress, handleChatDelta,
  attachDispatchCancel, agentFailureMessage, renderRunFailure,
});
const { upsertTaskCard, renderTasks, renderTaskDetail, renderSkillCard, resetTaskCardControllers, retireTaskCardControllers } = createTaskCards({
  document, state, $, renderChatTimeline, scrollChat, setTimelineNode,
  loadTaskDetail, switchView, continueTask, emptyState, appendArtifactList, renderTaskPlan,
  submitTaskFeedback, submitSkillFeedback, prepareTargets, refreshQuery: queryOaPending, probeRecovery:probeOaPendingRecovery,
  prepareRecovery:prepareOaPendingRecovery, getScope:() => sessionScope,
  restartOaLogin:async instance => {
    const scope = sessionScope;
    if (await switchView("chat") === false || !scope.current()) return;
    if (!state.conversation?.activeId && state.hostChoices?.default_instance_id !== instance) {
      toast("请先切换到这张登录卡所属的宿主。", true);
      return;
    }
    if (state.activeStreams.size || state.composerSkillTrial || state.hostBlocked || state.conversationBlocked)
      return toast("请先核对当前入口，等待本轮结束后再登录。", true);
    const context = state.conversation?.context;
    await executeChatMessage("登录 OA", undefined, [], undefined, undefined, undefined,
      undefined, undefined, context && {...context,detached:true});
  },
  openPreparation:(taskId,options) => preparationHandoff.start(taskId,options), viewState,
  queryRemaining:queryOaBatchRemaining,
  onWatch:target => openBusinessWatch(target),
  loadHistoryPage:(taskId,cursor) => scopedApi(sessionScope)(`/api/tasks/${encodeURIComponent(taskId)}/oa-history/next`,
    {method:"POST",body:{cursor},csrf:true,timeoutMs:45000}),
});
const taskSearch = createTaskSearch({state,$,getScope:() => sessionScope,
  request:(path,scope) => scopedApi(scope)(path,{timeoutMs:15000}),renderTasks,viewState,
  onApply:() => {
    viewScope.replace('task-detail').dispose();
    state.taskDetailRequest++; state.selectedTaskId = null;
    const detail = $('#task-detail');
    detail.replaceChildren(emptyState('选择一个任务查看进展'));
    detail.classList.add('mobile-empty'); delete detail.dataset.taskId;
  }});
const businessWatches = createBusinessWatches({document, $, getScope:() => viewScope,
  request:(path,scope,options) => scopedApi(scope)(path,options)});
const dailyDigestSettings = createDailyDigestSettings({document, $, getScope:() => viewScope,
  request:(path,scope,options) => scopedApi(scope)(path,options)});
const todayPanel = createToday({document, $, getScope:() => viewScope, selection:() => state.hostChoices,
  request:(path,scope,options) => scopedApi(scope)(path,options), queryPending:queryOaPending,
  openTask:taskId => loadTaskDetail(taskId),
  openWatch:async id => {
    const current = viewScope;
    await selectTaskPanel("watches");
    if (current.current() && state.taskPanel === "watches") await businessWatches.select(id);
  }});
const inbox = createNotifications({document, $, toast,
  request:async (path,scope,options) => {
    const data = await scopedApi(scope)(path,options);
    if (data.accountId !== state.account?.accountId) throw new Error('Workspace account changed');
    return data;
  },
  queryDigest:async (item, number) => {
    const scope=sessionScope, view=state.conversation;
    if (!view?.capabilities?.unified || view.access !== "active" || !view.activeId || state.hostBlocked || state.conversationBlocked ||
        state.activeStreams.size || state.composerSkillTrial || state.hostChanging ||
        !/^[0-9a-f]{64}$/.test(item.id) || !Number.isSafeInteger(number) || number < 1)
      return toast("请先选择可用会话，再核对简报原项。", true);
    if (await switchView("chat") === false || !scope.current() || state.conversation?.revision!==view.revision ||
        state.conversation?.activeId!==view.activeId) return false;
    const context=view.context && {...view.context,detached:true};
    await executeChatMessage("查询我的 OA 待办", undefined, [], undefined, undefined, undefined,
      undefined, undefined, context, {event:item.id, number});
    return true;
  },
  navigate:async item => {
    if (item.kind === "system") {
      const current = sessionScope;
      if (await switchView("chat") === false || !current.current()) return false;
      const input = $("#chat-form textarea[name='message']");
      const label = item.system === "oa" ? "OA" : "泰华";
      const cmd = item.system === "oa" ? "登录 OA" : "检查泰华登录状态";
      if (input && !input.value.trim()) input.value = cmd;
      input?.focus({preventScroll:true});
      toast("已切换到对话页，可发送「" + cmd + "」重新核验" + label + "登录状态。");
      return true;
    }
    const alreadyInTasks = state.activeView === 'tasks';
    const current = sessionScope;
    if (await switchView('tasks', undefined, {skipPanel:true}) === false || !current.current()) return false;
    const view = viewScope;
    const target = item.kind === 'watch' ? 'watches' : 'today';
    if (!alreadyInTasks || state.taskPanel !== target)
      await selectTaskPanel(target);
    if (!view.current() || state.taskPanel !== target) return false;
    if (item.kind === 'watch') return businessWatches.select(item.watchId);
    if (!todayPanel.ready()) return false;
    const log = item.kind==="log";
    const anchor = $(log ? '#log-reminder-settings' : '#today-title');
    if (log) anchor.open = true;
    anchor.scrollIntoView({block:'start'});
    return true;
  }});
async function openToday(intent) {
  const current = sessionScope;
  if (await switchView("tasks", undefined, {skipPanel:true}) === false || !current.current()) return;
  selectTaskPanel("today", {load:false});
  await todayPanel.activate(intent);
  if (intent !== "today" && current.current() && state.taskPanel === "today") $("#compare-title").scrollIntoView({block:"start"});
}
const skillPicker = createSkillPicker({ document, $, state, api, getScope: () => sessionScope, toast,
  savePreference:conversations.savePreference });
const { handleComposerPaste, handleComposerDragOver, handleComposerDragLeave,
  handleComposerDrop, addComposerFiles, clearComposerAttachments, renderComposerAttachments, beginComposerTrial, clearComposerTrial, renderComposerTrial, sendChat } = createComposer({
  document, state, $, toast, getScope: () => sessionScope, executeChatMessage, queryOaPending, openToday, skillPicker,
});
const { loadSkillDrafts, addSkillFeedback, canLeaveSkillEditor, canAutoReloadSkillEditor } = createSkillForms({
  document, state, $, api, startTrial, getScope: () => viewScope, showManager: () => skillLibrary.showManager(),
});
const personalMethods = createPersonalMethods({document, $, state, api, profileLabel, getScope: () => viewScope});
const skillLibrary = createSkillLibrary({
  personalMethods,
  document, $, state, api, getScope: () => viewScope, loadSkillDrafts, addSkillFeedback, selectSkill, emptyState,
});
const projectionOrder = createProjectionOrder({ onOverflow: () => scheduleChatRefresh(100, 1) });
const projectionQueue = createProjectionQueue({
  fetchBatch: async ids => {
    const ticket = projectionOrder.begin();
    const result = await scopedApi(sessionScope)(`/api/tasks/projections?ids=${encodeURIComponent(ids.join(","))}`);
    return { items: (result.items || []).filter(item => projectionOrder.accept(item.taskId, ticket)),
      unavailableTaskIds: (result.unavailableTaskIds || []).filter(id => projectionOrder.accept(id, ticket)) };
  },
  apply: detail => {
    upsertTaskCard(detail, { render: false });
    // Child progress changes the query row too. Only refresh an owned source
    // already on screen; its projection has no dependency back to the child.
    enqueueActionableSources(detail, {
      isVisible: sourceId => [...state.taskCards.values()].some(card => card.dataset.taskId === sourceId),
      invalidate: sourceId => projectionOrder.invalidate(sourceId),
      enqueue: sourceId => projectionQueue.enqueue(sourceId),
    });
    if (state.activeView === "tasks" && state.taskPanel === 'records' && state.selectedTaskId === detail.task.task_id) loadTaskDetail(detail.task.task_id);
  },
  retire: retireTaskCard,
  render: () => { renderChatTimeline(); scrollChat(); },
  onError: error => { if (!isCancellation(error)) toast(`更新任务失败：${friendlyError(error)}`, true, "task-projections"); },
  onOverflow: () => scheduleChatRefresh(100, 1),
  timers: { setTimeout: (fn, ms) => sessionScope.timeout(fn, ms), clearTimeout: id => lifecycle.clearTimer(id) },
});

document.addEventListener("DOMContentLoaded", bootstrap);
window.addEventListener("pagehide", () => {
  if (readingScroll) viewState.saveReading(readingScroll.snapshot());
  stopWorkspaceObservers();
  sessionScope.dispose();
});
window.addEventListener("pageshow", async (event) => {
  if (!event.persisted) return;
  if (state.account) await enterWorkspace(state.account);
  else {
    sessionScope = lifecycle.scope();
    viewScope = sessionScope.child();
    restoreEnrollment();
  }
});

function scopedApi(scope) {
  return (path, options = {}) => api(path, { ...options, scope });
}

function resetWorkspaceState(keepShared = false) {
  state.hostChoices = null;
  if (!keepShared) conversations.reset();
  $("#chat-form").inert = true;
  state.hostCapabilities = null;
  $("#workspace-host").disabled = true;
  $("#workspace-host").replaceChildren();
  $("#host-name").textContent = "智能体";
  inbox.reset();
  todayPanel.reset();
  businessWatches.reset();
  dailyDigestSettings.reset();
  selectTaskPanel('records', {load:false});
  taskSearch.reset();
  resetHistoryGroups();
  resetTaskCardControllers();
  projectionQueue.reset();
  projectionOrder.reset();
  historyControls = null;
  clearWorkspaceTimings();
  for (const name of ["liveMessages", "activeStreams", "historyMessages", "localMessages",
    "syncedMessages", "taskCards", "taskFeedback", "oaPendingRecovery", "batchRemaining", "actionableGroups", "skillCards", "taskCardMeta", "queryGroupOpen", "taskSyncTimers", "toasts"]) {
    state[name].clear();
  }
  state.tasks = [];
  state.recentSkillEvents = [];
  skillPicker.clear();
  skillLibrary.reset();
  state.skillHistoryRead = null;
  state.selectedTaskId = null;
  state.taskDetailRequest += 1;
  state.composerAttachments = [];
  clearComposerTrial();
  state.timelineCursor = 0;
  state.currentLoaded = false;
  state.timelineReconnectFailures = 0;
  state.chatTimelineOldestSequence = 0;
  state.chatTimelineHasOlder = false;
  state.chatTimelineLoadingOlder = false;
  state.historyLoading = false;
  state.unifiedHistory = false;
  state.historyCursor = null;
  state.historyHasMore = true;
  state.historyError = "";
  state.historyRestoring = false;
  state.legacyHistoryLoaded = false;
  state.legacyHistoryLoading = false;
  state.taskHistoryCursor = null;
  state.taskHistoryHasMore = true;
  state.taskHistoryLoading = false;
  state.gatewayStatusCheckActive = false;
  for (const selector of ["#task-list", "#task-detail", "#endpoint-list",
    "#skill-list", "#skill-authoring", "#telegram-links", "#composer-attachments", "#toast-region"]) $(selector).replaceChildren();
  if (!keepShared) {
    $("#chat-messages").replaceChildren();
    $("#chat-form textarea[name='message']").value = "";
  }
  $("#composer-attachments").hidden = true;
  setBusy($("#chat-form"), false);
  if (keepShared) renderComposerTrial();
  closeImageViewer();
}

async function bootstrap() {
  bindActions();
  try {
    const session = await api("/api/session");
    if (session.authenticated) {
      await enterWorkspace(session.account);
    } else {
      showAuth();
      await restoreEnrollment();
    }
  } catch (error) {
    if (isCancellation(error)) return;
    showAuth();
    showAuthError(error.message);
  }
}

function bindActions() {
  conversations.bind();
  $("#login-tab").addEventListener("click", () => switchAuth("login"));
  $("#enroll-tab").addEventListener("click", () => switchAuth("enroll"));
  $("#login-form").addEventListener("submit", login);
  $("#start-link").addEventListener("click", startEnrollment);
  $("#enroll-complete").addEventListener("submit", completeEnrollment);
  $("#logout-button").addEventListener("click", logout);
  $("#chat-form").addEventListener("submit", sendChat);
  $("#workspace-host").addEventListener("change", changeDefaultHost);
  $("#attach-image").addEventListener("click", () => {
    if (!state.conversation?.activeId && state.hostCapabilities && !state.hostCapabilities.includes("attachments")) {
      return toast("当前宿主尚未开放图片输入。", true);
    }
    $("#image-input").click();
  });
  $("#image-input").addEventListener("change", async (event) => {
    const input = event.currentTarget;
    await addComposerFiles(input.files);
    input.value = "";
  });
  const messageInput = $("#chat-form textarea[name='message']");
  messageInput.addEventListener("paste", handleComposerPaste);
  const composer = $("#chat-form");
  composer.addEventListener("dragover", handleComposerDragOver);
  composer.addEventListener("dragleave", handleComposerDragLeave);
  composer.addEventListener("drop", handleComposerDrop);
  $("#refresh-chat").addEventListener("click", () => {
    if (state.conversationBlocked) return reloadHostWorkspace();
    conversations.clearSendError();
    if (!state.conversation?.activeId) void conversations.refresh();
    loadChat();
    loadGatewayStatus();
  });
  $("#refresh-tasks").addEventListener("click", () => {
    if (state.taskPanel === 'today') return todayPanel.refresh();
    if (state.taskPanel !== 'watches') return loadTasks();
    businessWatches.refresh();
    dailyDigestSettings.refresh({review:true});
  });
  for (const [i, [id, panel]] of taskTabs.entries()) {
    $(id).addEventListener('click', () => selectTaskPanel(panel));
    $(id).addEventListener('keydown', event => {
      if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const index = event.key === "Home" ? 0 : event.key === "End" ? taskTabs.length - 1 :
        (i + (event.key === "ArrowLeft" ? -1 : 1) + taskTabs.length) % taskTabs.length;
      const [tab, next] = taskTabs[index];
      selectTaskPanel(next); $(tab).focus();
    });
  }
  taskSearch.bind();
  $("#refresh-endpoints").addEventListener("click", loadEndpoints);
  skillPicker.bind();
  skillLibrary.bind();
  $$(".nav-item").forEach((button) => {
    button.addEventListener("click", () => switchView(button.dataset.view));
  });
  document.addEventListener("visibilitychange", scheduleWorkspaceRefresh);
  window.addEventListener("focus", scheduleWorkspaceRefresh);
  $("#image-viewer-close").addEventListener("click", closeImageViewer);
  $("#image-viewer-backdrop").addEventListener("click", closeImageViewer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("#image-viewer").hidden) {
      closeImageViewer();
    }
  });
}

function showAuth() {
  $("#auth-view").hidden = false;
  $("#app-view").hidden = true;
}

function switchAuth(mode) {
  const login = mode === "login";
  $("#login-tab").classList.toggle("active", login);
  $("#enroll-tab").classList.toggle("active", !login);
  $("#login-tab").setAttribute("aria-selected", String(login));
  $("#enroll-tab").setAttribute("aria-selected", String(!login));
  $("#login-form").hidden = !login;
  $("#enroll-flow").hidden = login;
  showAuthError("");
}

async function login(event) {
  event.preventDefault();
  const loginForm = event.currentTarget;
  const form = new FormData(loginForm);
  setBusy(loginForm, true);
  showAuthError("");
  try {
    const result = await api("/api/login", {
      method: "POST",
      body: {
        username: form.get("username"),
        password: form.get("password"),
      },
    });
    await enterWorkspace(result.account);
  } catch (error) {
    if (isCancellation(error)) return;
    showAuthError(friendlyError(error));
  } finally {
    setBusy(loginForm, false);
  }
}

async function startEnrollment() {
  const button = $("#start-link");
  button.disabled = true;
  showAuthError("");
  try {
    const result = await api("/api/enrollment/start", {
      method: "POST",
      body: {},
    });
    renderEnrollmentPending(result);
    pollEnrollment();
  } catch (error) {
    if (isCancellation(error)) return;
    showAuthError(friendlyError(error));
    button.disabled = false;
  }
}

async function restoreEnrollment() {
  try {
    const result = await api("/api/enrollment/status");
    if (!result.active) return;
    switchAuth("enroll");
    if (result.state === "confirmed") {
      renderEnrollmentConfirmed();
    } else if (result.state === "pending") {
      $("#enroll-start").hidden = false;
      $("#enroll-pending").hidden = true;
      $("#start-link").disabled = false;
      showAuthError("页面已刷新，请重新生成配对码。");
    }
  } catch {}
}

function renderEnrollmentPending(result) {
  $("#enroll-start").hidden = true;
  $("#enroll-pending").hidden = false;
  $("#enroll-complete").hidden = true;
  $("#link-code").textContent = result.linkCode;
  $("#link-command").textContent = `/agentbridge link ${result.linkCode}`;
  $("#link-status").textContent = "等待可信端确认";
}

function pollEnrollment() {
  lifecycle.clearTimer(state.enrollmentTimer);
  state.enrollmentTimer = sessionScope.interval(async () => {
    try {
      const result = await api("/api/enrollment/status");
      if (result.state === "confirmed") {
        lifecycle.clearTimer(state.enrollmentTimer);
        renderEnrollmentConfirmed();
      } else if (["expired", "consumed"].includes(result.state)) {
        lifecycle.clearTimer(state.enrollmentTimer);
        $("#link-status").textContent = "配对码已失效";
        $("#start-link").disabled = false;
      }
    } catch {}
  }, 1500);
}

function renderEnrollmentConfirmed() {
  $("#enroll-pending").hidden = true;
  $("#enroll-complete").hidden = false;
}

async function completeEnrollment(event) {
  event.preventDefault();
  const enrollmentForm = event.currentTarget;
  const form = new FormData(enrollmentForm);
  const password = String(form.get("password") || "");
  if (password !== String(form.get("passwordConfirm") || "")) {
    showAuthError("两次输入的密码不一致。");
    return;
  }
  setBusy(enrollmentForm, true);
  try {
    const result = await api("/api/enrollment/complete", {
      method: "POST",
      body: {
        username: form.get("username"),
        password,
      },
    });
    await enterWorkspace(result.account);
  } catch (error) {
    if (isCancellation(error)) return;
    showAuthError(friendlyError(error));
  } finally {
    setBusy(enrollmentForm, false);
  }
}

function showHostChoices(choices) {
  if (state.hostChoices?.default_instance_id !== choices.default_instance_id) state.hostCapabilities = null;
  if (state.webPage && state.conversation?.activeId) {
    const members=state.conversation.conversations.find(c=>c.id===state.conversation.activeId)?.endpointIds||[];
    const web=state.conversation.endpoints.filter(e=>e.channel==="web" && members.includes(e.id));
    const match=web.find(e=>e.instanceId===state.pageHost)||web.find(e=>e.instanceId===choices.default_instance_id)||web[0];
    if (match && choices.items.some(i=>i.instance_id===match.instanceId && i.selectable))
      choices={...choices,default_instance_id:match.instanceId,default_unavailable:false};
  }
  state.hostChoices = choices;
  const select = $("#workspace-host");
  select.replaceChildren();
  if (!choices.default_instance_id) select.add(new Option("请选择宿主", "", true, true));
  for (const item of choices.items) {
    const option = new Option(item.display_name, item.instance_id);
    option.disabled = !item.selectable;
    select.add(option);
  }
  select.value = choices.default_instance_id || "";
  select.disabled = Boolean(state.hostChanging) || !choices.items.some(item => item.selectable);
  $("#host-name").textContent = select.selectedOptions[0]?.textContent || "暂无宿主";
  conversations.sync();
}

async function loadHostChoices(scope = sessionScope) {
  try {
    const [choices] = await Promise.all([scopedApi(scope)("/api/hosts"), conversations.load(scope)]);
    scope.assertCurrent();
    if (state.conversation?.activeId && !state.conversationBlocked) {
      skillPicker.clear();
      clearComposerTrial();
      if (state.composerAttachments.some(item => item.sharedConversation !== state.conversation.activeId)) {
        clearComposerAttachments();
      }
    }
    renderComposerAttachments();
    showHostChoices(choices);
  } catch (error) {
    if (scope.current()) {
      conversations.block("未能核对宿主与会话，请刷新对话后重试。");
      toast(friendlyError(error), true, "host-options");
    }
  }
}

async function changeDefaultHost() {
  const scope = sessionScope;
  const select = $("#workspace-host");
  const form = $("#chat-form");
  if (state.hostChanging || !state.hostChoices) return;
  if (form.inert || form.elements.message.disabled || state.activeStreams?.size) {
    select.value = state.hostChoices.default_instance_id || "";
    return;
  }
  const target = select.value;
  if (target === state.hostChoices.default_instance_id) return;
  const change = Symbol();
  state.hostChanging = change;
  select.disabled = true;
  conversations.sync();
  try {
    const local=state.webPage && state.conversation?.activeId;
    if (local) state.pageHost=target;
    const choices = local ? {...state.hostChoices,default_instance_id:target,default_unavailable:false} :
      await scopedApi(scope)("/api/hosts/default", {method:"POST", csrf:true, timeoutMs:15000,
      body:{instanceId:target, expectedRevision:state.hostChoices.revision}});
    scope.assertCurrent();
    if (state.conversation?.activeId && !state.conversationBlocked && choices?.default_instance_id === target) {
      // Revalidate the same web cursor. Never replace it with another tab's
      // selection or import a private history on an ordinary host switch.
      const verified = await conversations.refresh({switchingHost:true});
      scope.assertCurrent();
      if (verified) await reloadHostWorkspace({sharedChoices:choices});
      else {
        showHostChoices(choices);
        if (!state.conversationBlocked) conversations.block("宿主已切换，未能核对当前会话。请刷新对话后再发送。");
      }
    } else {
      await reloadHostWorkspace();
    }
  } catch (error) {
    if (!scope.current()) return;
    if (error.code === "HOST_REVISION_CONFLICT") {
      if (!await reloadHostWorkspace()) return;
    }
    toast(friendlyError(error), true, "host-default");
  } finally {
    if (state.hostChanging === change) {
      state.hostChanging = null;
      if (state.hostChoices) {
        showHostChoices(state.hostChoices);
        if (!form.inert && !state.hostBlocked && state.activeView === "chat") {
          form.elements.message.focus({preventScroll:true});
        }
      }
      conversations.sync();
    }
  }
}

async function reloadHostWorkspace({message, attachments, skillTrial, skillChoice, sharedChoices} = {}) {
  const input = $("#chat-form textarea[name='message']");
  const draft = input.value || message || "";
  const images = attachments ?? [...state.composerAttachments];
  const trial = skillTrial ?? state.composerSkillTrial;
  const choice = skillChoice ?? state.composerSkillChoice;
  const conversationId = state.conversation?.activeId;
  const epoch = state.conversation?.conversations.find(c => c.id === conversationId)?.epoch;
  const account = state.account;
  // enterWorkspace clears controls synchronously. Retain tab-local context
  // through that reset only; load() verifies ownership before enabling sends.
  let reload;
  state.refreshingWorkspace = true;
  try {
    reload = enterWorkspace(account, sharedChoices);
  } finally {
    state.refreshingWorkspace = false;
  }
  const scope = sessionScope;
  // Private views reset synchronously. Restore before waiting for history so
  // later edits cannot be overwritten. Shared switches keep the textarea.
  if (trial) beginComposerTrial(trial);
  state.composerAttachments = images;
  renderComposerAttachments();
  if (input.value !== draft) input.value = draft;
  await reload;
  if (scope.current() && choice && !trial && !state.conversationBlocked &&
      conversationId === state.conversation?.activeId &&
      epoch === state.conversation?.conversations.find(c => c.id === conversationId)?.epoch &&
      !state.composerSkillChoice) {
    // Recheck against the newly loaded catalog. A stale choice must not turn
    // into an automatic match when the user switches hosts or refreshes.
    void skillPicker.expand(choice);
  }
  return scope.current() && state.account === account && Boolean(state.hostChoices);
}

async function enterWorkspace(account, sharedChoices) {
  // Rebuild host-scoped readers and caches, leaving the verified shared
  // transcript, reading position and textarea (including its selection) intact.
  const keepShared = Boolean(sharedChoices && state.account === account && state.conversation?.activeId);
  const reading = keepShared ? readingScroll?.snapshot() : null;
  if (state.account !== account) state.hostChanging = state.webPage = state.pageHost = null;
  stopWorkspaceObservers();
  sessionScope.dispose();
  sessionScope = lifecycle.scope();
  viewScope = sessionScope.child();
  const accountScope = sessionScope;
  resetWorkspaceState(keepShared);
  state.account = account;
  taskSearch.restore();
  initialReading = null;
  readingScroll?.dispose();
  readingScroll = createReadingScroll({container:$('#chat-messages'),notice:$('#chat-new-content'),save:value => viewState.saveReading(value)});
  historyAutoload = createHistoryAutoload({container:$('#chat-messages'), scope:accountScope,
    load:loadMoreHistory, pending:() => historyPresentation(state).pending,
    ready:() => state.currentLoaded && !state.historyLoading && !state.historyRestoring,
    active:() => state.activeView === 'chat'});
  $("#auth-view").hidden = true;
  $("#app-view").hidden = false;
  $("#account-name").textContent = account.username;
  void inbox.start(accountScope);
  if (keepShared) {
    showHostChoices(sharedChoices);
    state.sharedHistoryLoaded = false;
  } else await loadHostChoices(accountScope);
  if (!accountScope.current()) return;
  if (!keepShared && state.conversation?.capabilities?.unified) conversations.directory?.restoreDraft();
  initialReading = reading || viewState.reading();
  if (await switchView("chat") === false || !accountScope.current()) return;
  loadTasks();
  if (keepShared) {
    await loadChat();
    if (!accountScope.current()) return;
    openTimelineStream();
    startWorkspaceObservers();
    loadGatewayStatus();
    return;
  }
  loadChat().finally(() => {
    if (!accountScope.current()) return;
    openTimelineStream();
    startWorkspaceObservers();
    loadGatewayStatus();
  });
}

async function logout() {
  const scope = sessionScope;
  if (!await canLeaveSkillEditor() || !scope.current()) return;
  viewState.clear(); readingScroll?.dispose(); readingScroll = null;
  try {
    if (viewStorage) {
      for (const key of Object.keys(viewStorage)) {
        if (key.startsWith("agentbridge:draft:")) viewStorage.removeItem(key);
      }
    }
  } catch {}
  stopWorkspaceObservers();
  sessionScope.dispose();
  sessionScope = lifecycle.scope();
  viewScope = sessionScope.child();
  state.webPage=state.pageHost=null;
  state.account = null;
  $("#credential-notice").hidden = true;
  $("#credential-notice").textContent = "";
  resetWorkspaceState();
  showAuth();
  setBusy($("#login-form"), true);
  setBusy($("#enroll-complete"), true);
  try {
    await api("/api/logout", { method: "POST", body: {}, csrf: true });
  } catch {}
  location.reload();
}

async function switchView(view, permit, {skipPanel = false} = {}) {
  if (view === state.activeView && view === "skills") return true;
  const previousScope = viewScope;
  if (!await canLeaveSkillEditor(permit) || !previousScope.current()) return false;
  if (view !== 'chat') preparationHandoff.cancel();
  if (view !== state.activeView) {
    todayPanel.deactivate();
    businessWatches.deactivate();
    dailyDigestSettings.deactivate();
    viewScope.dispose();
    viewScope = sessionScope.child();
  }
  state.activeView = view;
  const appShell = $("#app-view");
  if (appShell) appShell.dataset.view = view;
  if (view !== "chat") conversations?.directory?.closeDrawer?.();
  $$(".nav-item").forEach((item) => {
    const selected = item.dataset.view === view;
    item.classList.toggle("active", selected);
    if (selected) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  $$(".workspace-view").forEach((item) => {
    item.hidden = item.id !== `view-${view}`;
  });
  if (view === "tasks") {
    $("#task-detail").classList.add("mobile-empty");
    if (!skipPanel) activateTaskPanel(state.taskPanel);
  }
  if (view === "endpoints") loadEndpoints();
  if (view === "skills") {
    skillLibrary.reset();
    skillLibrary.load();
  }
  return true;
}

const taskTabs = [["#task-records-tab","records"], ["#today-tab","today"], ["#business-watches-tab","watches"]];
function activateTaskPanel(panel) {
  if (panel === "today") return todayPanel.activate();
  if (panel === "watches") {
    dailyDigestSettings.activate();
    return businessWatches.activate();
  }
  return loadTasks();
}

function selectTaskPanel(panel, {load = true} = {}) {
  state.taskPanel = panel;
  for (const [id, name] of taskTabs) {
    const selected = panel === name;
    $(id).classList.toggle("active", selected); $(id).setAttribute("aria-selected", String(selected));
    $(id).tabIndex = selected ? 0 : -1;
    $(id.replace("-tab","-panel")).hidden = !selected;
  }
  if (panel !== "records") { viewScope.replace("task-detail").dispose(); state.taskDetailRequest++; }
  todayPanel.deactivate();
  businessWatches.deactivate();
  dailyDigestSettings.deactivate();
  if (load && state.activeView === "tasks") return activateTaskPanel(panel);
}

async function openBusinessWatch(target) {
  const accountScope = sessionScope.replace('watch-open');
  if (await switchView('tasks') === false || !accountScope.current()) return;
  selectTaskPanel('watches',{load:false});
  dailyDigestSettings.activate();
  await businessWatches.activate();
  if (accountScope.current() && state.activeView === 'tasks' && state.taskPanel === 'watches')
    await businessWatches.createFrom(target);
}

async function startTrial(trial, permit) {
  if (state.conversation?.activeId && (state.hasTurnDraft || state.composerAttachments.length ||
      state.composerSkillChoice || $("#chat-form").elements.message.value || state.activeStreams.size)) {
    toast("请先处理当前草稿或等待本轮结束，再试用助手。", true);
    return false;
  }
  const scope = sessionScope;
  if (await switchView("chat", permit) === false || !scope.current()) return false;
  beginComposerTrial(trial);
  return true;
}

async function selectSkill(item, catalog, example) {
  const scope = sessionScope;
  const input = $("#chat-form textarea[name='message']");
  if (state.conversationBlocked || state.hostBlocked || $("#chat-form").inert) {
    return toast("请先核对会话状态和默认宿主，再选择助手。", true);
  }
  if (input.disabled || state.hostChanging) {
    toast("当前消息仍在处理，请稍后选择助手。", true);
    return;
  }
  if (await switchView("chat") === false || !scope.current()) return;
  clearComposerTrial();
  skillPicker.choose(item, catalog);
  if (example && !input.value.trim()) {
    input.value = example;
    input.dispatchEvent(new Event("input"));
    const slot = example.indexOf("____");
    if (slot >= 0) input.setSelectionRange(slot, slot + 4);
  } else if (example) toast("已选择助手，保留了输入框中的原文。");
  input.focus();
}

async function loadGatewayStatus() {
  const scope = sessionScope;
  const api = scopedApi(scope);
  if (
    !state.account ||
    !state.gatewayStatusPolling ||
    state.gatewayStatusCheckActive
  ) {
    return;
  }
  const element = $("#gateway-state");
  const dot = element.querySelector(".status-dot");
  lifecycle.clearTimer(state.gatewayStatusTimer);
  state.gatewayStatusTimer = null;
  state.gatewayStatusCheckActive = true;
  let available = false;
  try {
    const [result, credential] = await Promise.all([api("/api/gateway").catch(() => ({available:false,code:"连接状态读取失败"})), api("/api/credential-health")]);
    scope.assertCurrent();
    available = Boolean(result.available) && !credential.blocked;
    const capabilities = result.instanceId === state.hostChoices?.default_instance_id && Array.isArray(result.capabilities)
      ? result.capabilities : null;
    state.hostCapabilities = capabilities;
    const attach = $("#attach-image");
    const unavailable = !state.conversation?.activeId && capabilities && !capabilities.includes("attachments");
    attach.setAttribute("aria-disabled", String(Boolean(unavailable)));
    attach.title = unavailable ? "当前宿主尚未开放图片输入" :
      state.conversation?.activeId ? "添加共享附件，仅保存到本会话" : "添加图片";
    const notice = $("#credential-notice");
    notice.textContent = credential.message || "";
    notice.hidden = !credential.message;
    // Expiry and renewal can change presentation without a task event/version.
    const pending = [...state.taskCards.values()].filter(card => card.dataset.preparationPending === 'true');
    for (const card of pending.slice(0,32)) projectionQueue.enqueue(card.dataset.taskId);
    dot.className = `status-dot ${available ? "online" : "offline"}`;
    element.title = available
      ? `${$("#host-name").textContent} ${result.adapterVersion || result.version || "已连接"}`
      : `${$("#host-name").textContent} 不可用：${result.code}`;
  } catch {
    if (!scope.current()) return;
    dot.className = "status-dot offline";
  } finally {
    if (!scope.current()) return;
    state.gatewayStatusCheckActive = false;
    if (state.account && state.gatewayStatusPolling) {
      state.gatewayStatusTimer = sessionScope.timeout(
        loadGatewayStatus,
        available
          ? GATEWAY_STATUS_ONLINE_POLL_MS
          : GATEWAY_STATUS_OFFLINE_POLL_MS,
      );
    }
  }
}

async function loadChat() {
  if (state.conversationBlocked) return;
  if (state.conversation?.activeId || state.conversation?.capabilities?.unified) {
    if (state.sharedHistoryLoaded) return conversations.refresh();
    state.sharedHistoryLoaded = true;
    conversations.render();
    readingScroll?.restore(initialReading);
    initialReading = null;
    markWorkspaceTiming("chat_loaded");
    return;
  }
  if (state.historyRestoring) return;
  const scope = sessionScope.replace("chat-load");
  const api = scopedApi(scope);
  const container = $("#chat-messages");
  try {
    const ticket = projectionOrder.begin();
    const snapshot = await api("/api/current?active_limit=20&recent_limit=8&message_limit=80&history_limit=32");
    scope.assertCurrent();
    const initial = applyCurrentSnapshot(state, snapshot, {
      ingest: ingestTimelineEntry,
      upsert: (detail, options) => { if (projectionOrder.accept(detail?.task?.task_id, ticket)) upsertTaskCard(detail, options); },
      retire: id => { if (projectionOrder.accept(id, ticket)) retireTaskCard(id); },
    });
    dismissTerminalLiveMessages();
    restoreActiveDispatches(snapshot.dispatches?.items || []);
    renderChatTimeline();
    const skillRead = state.unifiedHistory ? hydrateSkillCards() : null;
    if (initial) {
      const reading = initialReading; initialReading = null;
      if (reading?.anchor && !reading.atBottom) {
        state.historyRestoring = true;
        renderChatTimeline();
        try {
          let missingSkillNotice = '';
          if (reading.anchor.startsWith("skill:")) {
            const events = await (skillRead || hydrateSkillCards());
            if (!events?.some(event => `skill:${event.event_id}` === reading.anchor)) {
              missingSkillNotice = events ? '近期助手记录中没有上次阅读的卡片，已显示当前对话。'
                : '助手使用记录暂时无法加载，已显示当前对话，稍后会自动重试。';
            }
          }
          scope.assertCurrent();
          const restored = await restoreHistoryAnchor({reading, scope,
            hasAnchor:key => [...container.children].some(node => timelineNodeMatchesKey(node, key)),
            pending:() => !missingSkillNotice && historyPresentation(state).pending,
            load:loadMoreHistory,
            progress:() => JSON.stringify([state.historyCursor,state.historyHasMore,state.legacyHistoryLoaded]),
          });
          scope.assertCurrent();
          if (restored.status === 'exhausted' && missingSkillNotice) toast(missingSkillNotice, false, 'skill-reading-anchor');
          else if (restored.status === 'limit') state.historyError = "已恢复部分历史，可继续向上翻阅加载更早内容。";
          else if (['exhausted','stalled'].includes(restored.status)) state.historyError = "原阅读位置已无法精确恢复，已显示当前可读取的历史内容。";
        } finally {
          if (scope.current()) { state.historyRestoring = false; renderChatTimeline(); }
        }
      }
      scope.assertCurrent();
      readingScroll?.restore(reading);
      if (!state.historyHasMore && !state.legacyHistoryLoaded && state.unifiedHistory) await loadMoreHistory();
    }
    markWorkspaceTiming("chat_loaded");
  } catch (error) {
    if (isCancellation(error)) return;
    if (container.childElementCount === 0) {
      container.replaceChildren(messageElement({ role: "system", text: `工作区暂时不可用：${friendlyError(error)}` }));
    } else toast(friendlyError(error), true, "current-load");
  }
}

function messageElement(message) {
  const item = document.createElement("article");
  item.className = `message ${message.role}`;
  item.dataset.messageRole = String(message.role || "");
  item.dataset.messageTextHash = textHash(message.text);
  const text = document.createElement("div");
  if (message.role === "assistant") {
    item.append(replyHostLabel(document, message.source || message));
    // Preserve literal signs, spacing and markup from a local file extraction.
    if (message.contextUsage?.media?.method) text.textContent = message.text;
    else renderMarkdown(text, message.text);
  } else text.textContent = message.text;
  item.append(text);
  appendMessageImages({document, container:item, images:message.images, formatTime,
    onOpen:openImageViewer, scope:sessionScope});
  if (message.role === "user" && message.skillChoice) {
    const choice = message.skillChoice;
    const note = document.createElement("small");
    note.className = "message-meta";
    note.textContent = choice.disabled ? "本轮不用助手" :
      ["本轮指定助手", choice.skill_id, choice.version, profileLabel(choice.profile), choice.source_id].filter(Boolean).join(" · ");
    item.append(note);
  }
  if (message.timestamp || message.sourceLabel) {
    const time = document.createElement("time");
    time.className = "message-meta";
    time.textContent = [
      message.sourceLabel,
      message.timestamp ? formatTime(message.timestamp) : null,
    ].filter(Boolean).join(" · ");
    item.append(time);
  }
  return item;
}

function openImageViewer({ source, downloadSource, fileName, expiresAt }) {
  if (!source) return;
  const viewer = $("#image-viewer");
  const image = $("#image-viewer-image");
  const caption = $("#image-viewer-caption");
  const download = $("#image-viewer-download");
  viewer.dataset.mediaSource = source;
  const expires = Date.parse(expiresAt || "");
  if (Number.isFinite(expires)) {
    const expireViewer = () => {
      if (viewer.hidden || viewer.dataset.mediaSource !== source) return;
      if (Date.now() >= expires) { closeImageViewer(); toast("原图保留期限已到，历史消息仍可查看。"); }
      else sessionScope.timeout(expireViewer, Math.min(2147483647, Math.max(1, expires - Date.now() + 1)));
    };
    sessionScope.timeout(expireViewer, Math.min(2147483647, Math.max(1, expires - Date.now() + 1)));
  }
  image.src = source;
  image.alt = fileName;
  caption.textContent = fileName;
  download.href = downloadSource || source;
  download.download = fileName;
  download.setAttribute("aria-label", `下载原图 ${fileName}`);
  viewer.hidden = false;
  document.body.classList.add("image-viewer-open");
  $("#image-viewer-close").focus();
}

function closeImageViewer() {
  const viewer = $("#image-viewer");
  if (viewer.hidden) return;
  viewer.hidden = true;
  $("#image-viewer-image").removeAttribute("src");
  $("#image-viewer-download").removeAttribute("href");
  document.body.classList.remove("image-viewer-open");
}

function setTimelineNode(node, { key, createdAt, order = 0 }) {
  const parsed = parseTimestampMilliseconds(createdAt);
  node.dataset.timelineKey = String(key);
  node.dataset.timelineAt = String(
    Number.isFinite(parsed) ? parsed : Number(order) || 0,
  );
  node.dataset.timelineOrder = String(Number(order) || 0);
}

function ingestTimelineEntry(entry, render = true, advanceCursor = true) {
  markWorkspaceTiming("timeline_received", {taskId:entry?.task_id});
  const sequence = Number(entry?.sequence) || 0;
  if (advanceCursor) state.timelineCursor = Math.max(state.timelineCursor, sequence);
  if (entry?.entry_type === "chat_message") {
    if (entry.source?.is_origin) {
      reconcileOriginChatMessage(entry, render);
      return;
    }
    if (!entry.entry_id || !entry.text) return;
    let item = state.syncedMessages.get(entry.entry_id);
    if (!item) {
      item = messageElement({
        role: entry.role === "user" ? "user" : "assistant",
        source: entry.source,
        text: entry.text,
        images: timelineEntryImages(entry),
        timestamp: entry.created_at,
        sourceLabel: entry.source?.display_label || "其他端",
      });
      if (entry.referenceable && entry.source?.client_type === "telegram") {
        const quote = document.createElement("button");
        quote.type = "button";
        quote.className = "secondary";
        quote.textContent = "引用这条消息";
        quote.addEventListener("click", () => {
          const input = $("#chat-form textarea[name='message']");
          if (input.disabled) return;
          const prefix = `继续电报消息 ${entry.entry_id}，`;
          if (!input.value.startsWith(prefix)) input.value = prefix + input.value;
          input.focus();
        });
        item.append(quote);
      }
      state.syncedMessages.set(entry.entry_id, item);
    }
    if (entry.role === "user" && (entry.workLogRecovery || item.workLogRecovery)) renderWorkLogRecovery(item, entry.workLogRecovery);
    item.dataset.messageKey = String(entry.message_key || "");
    setTimelineNode(item, {
      key: `timeline:${entry.entry_id}`,
      createdAt: entry.created_at,
      order: sequence,
    });
    if (render) {
      renderChatTimeline();
      scrollChat();
    }
    return;
  }
  if (entry?.entry_type === "task_event") {
    const taskId = entry.task_id || entry.payload?.taskId;
    const eventType = entry.payload?.eventType;
    if (eventType === "task.business.progress") markWorkspaceTiming("phase_received", {
      taskId, operationId:entry.payload.operationId, requestId:entry.payload.requestId, phase:entry.payload.phase});
    // An event updates the business container; interaction IDs remain children.
    const cardKey = `${taskId}:summary`;
    if (taskId && !state.taskCardMeta.has(cardKey)) {
      state.taskCardMeta.set(cardKey, {
        createdAt: entry.created_at,
        sequence,
      });
    }
    if (render) scheduleTaskSync(taskId, eventType);
  }
}

function renderChatTimeline() {
  if (state.conversationBlocked) return;
  if (state.conversation?.activeId || state.conversation?.capabilities?.unified) return conversations.render();
  const container = $("#chat-messages");
  const stable = [
    ...state.historyMessages.values(),
    ...state.localMessages.values(),
    ...state.syncedMessages.values(),
    ...state.taskCards.values(),
    ...state.skillCards.values(),
  ].filter(Boolean);
  stable.sort((left, right) => {
    const time =
      Number(left.dataset.timelineAt) - Number(right.dataset.timelineAt);
    if (time !== 0) return time;
    const order =
      Number(left.dataset.timelineOrder) -
      Number(right.dataset.timelineOrder);
    if (order !== 0) return order;
    return String(left.dataset.timelineKey).localeCompare(
      String(right.dataset.timelineKey),
    );
  });
  const live = [...state.liveMessages.values()]
    .map((item) => item.item)
    .filter((item) => item?.isConnected);
  const controls = olderChatControl();
  if (stable.length === 0 && live.length === 0) {
    resetHistoryGroups();
    const welcome = messageElement({ role: "system", text: "开始一个新的工作会话" });
    welcome.classList.add("chat-welcome");
    const mark = document.createElement("span");
    mark.className = "brand-mark";
    mark.setAttribute("aria-hidden", "true");
    welcome.prepend(mark);
    reconcileChildren(container, [controls, welcome]);
    return;
  }
  reconcileChildren(container, [controls, ...groupQueryCards(stable), ...live]);
  restoreHistoryCardState(container);
}

function olderChatControl() {
  if (!historyControls) {
    const wrapper = document.createElement("div"); wrapper.className = "chat-history-control";
    const button = document.createElement("button"); button.type = "button"; button.className = "secondary compact";
    button.addEventListener("click", () => {
      if (historyAutoload) void historyAutoload.load();
      else void loadMoreHistory();
    });
    const notice = document.createElement("p"); notice.className = "history-range-notice";
    notice.setAttribute("role", "status"); wrapper.append(button, notice);
    historyControls = {wrapper, button, notice};
  }
  const display = historyPresentation(state);
  historyControls.button.hidden = !display.pending;
  historyControls.button.disabled = display.busy;
  historyControls.button.textContent = display.label;
  historyControls.notice.textContent = display.notice;
  return historyControls.wrapper;
}

async function loadMoreHistory() {
  if (state.conversationBlocked || state.conversation?.activeId) return false;
  const scope = sessionScope;
  let reading = readingScroll?.snapshot();
  if (state.historyLoading) return false;
  if (state.unifiedHistory) {
    state.historyLoading = true; state.historyError = ""; renderChatTimeline();
    try {
      if (state.historyHasMore) {
        const query = new URLSearchParams({limit:'32'});
        if (state.historyCursor) {
          query.set('before_created_at',state.historyCursor.createdAt);
          query.set('before_kind',state.historyCursor.kind);
          query.set('before_id',state.historyCursor.id);
        }
        const ticket = projectionOrder.begin();
        const page = await scopedApi(scope)(`/api/history?${query}`);
        scope.assertCurrent();
        reading = readingScroll?.snapshot();
        applyHistoryPage(state,page,{ingest:ingestTimelineEntry,
          upsert:(detail,options) => { if (projectionOrder.accept(detail.task.task_id,ticket)) upsertTaskCard(detail,options); },
          retire:id => { if (projectionOrder.accept(id,ticket)) retireTaskCard(id); }});
        addVisibleSkillCards();
      } else if (!state.legacyHistoryLoaded) {
        await loadLegacyHistory();
        reading = readingScroll?.snapshot();
      }
      scope.assertCurrent();
      return true;
    } catch (error) {
      reading = readingScroll?.snapshot();
      if (!isCancellation(error) && scope.current()) state.historyError = `历史内容暂时无法加载：${friendlyError(error)}。请点击重试。`;
      return false;
    } finally {
      if (scope.current()) {
        state.historyLoading = false; renderChatTimeline();
        if (reading) readingScroll?.restore(reading);
      }
    }
  }
  try {
    await loadHistoryPage({state, getScope:() => sessionScope,
      loadMessages:loadOlderChatMessages, loadTasks:loadTaskHistory, loadLegacy:loadLegacyHistory,
      render:renderChatTimeline});
  } catch (error) {
    if (!isCancellation(error)) toast(`加载历史内容失败：${friendlyError(error)}`, true);
    return false;
  } finally {
    if (scope.current() && reading) readingScroll?.restore(reading);
  }
  return true;
}

async function loadLegacyHistory() {
  if (state.legacyHistoryLoading || state.legacyHistoryLoaded) return;
  const scope = sessionScope.replace("legacy-history");
  state.legacyHistoryLoading = true; renderChatTimeline();
  try {
    const history = await scopedApi(scope)("/api/chat/history?limit=120");
    scope.assertCurrent();
    const legacyMessages = history.source === "workspace_timeline" ? [] : history.messages || [];
    for (const [index, message] of legacyMessages.entries()) {
      const key = historyMessageKey(message, index), hash = textHash(message.text);
      const timestamp = parseTimestampMilliseconds(message.timestamp);
      const alreadySynced = [...state.syncedMessages.values()].some(item =>
        !String(item.dataset.messageKey || "").startsWith("workspace:quick-query:user:") &&
        item.dataset.messageRole === String(message.role || "") && item.dataset.messageTextHash === hash &&
        (!Number.isFinite(timestamp) || Math.abs(Number(item.dataset.timelineAt) - timestamp) <= 5 * 60 * 1000));
      if (alreadySynced) continue;
      const item = messageElement(message);
      setTimelineNode(item, { key, createdAt: message.timestamp, order: index });
      state.historyMessages.set(key, item);
    }
    state.legacyHistoryLoaded = true;
    if (!state.unifiedHistory) void hydrateSkillCards();
  } catch (error) {
    throw error;
  } finally {
    if (scope.current()) {
      const reading = readingScroll?.snapshot();
      state.legacyHistoryLoading = false; renderChatTimeline();
      if (reading) readingScroll?.restore(reading);
    }
  }
}

async function loadTaskHistory() {
  if (state.taskHistoryLoading || !state.taskHistoryHasMore) return;
  const scope = sessionScope.replace("task-history"), request = scopedApi(scope);
  const container = $("#chat-messages"), height = container.scrollHeight, top = container.scrollTop;
  state.taskHistoryLoading = true; renderChatTimeline();
  try {
    const query = new URLSearchParams({ limit: "32" });
    if (state.taskHistoryCursor) {
      query.set("before_updated_at", state.taskHistoryCursor.updatedAt);
      query.set("before_task_id", state.taskHistoryCursor.taskId);
    }
    const page = await request(`/api/tasks/history?${query}`);
    scope.assertCurrent();
    const ids = (page.items || []).map(task => task.task_id);
    if (ids.length) {
      const ticket = projectionOrder.begin();
      const projections = await request(`/api/tasks/projections?ids=${encodeURIComponent(ids.join(","))}`);
      scope.assertCurrent();
      for (const item of projections.items || []) {
        if (item.detail && projectionOrder.accept(item.taskId, ticket)) upsertTaskCard(item.detail, { render: false });
      }
      for (const id of projections.unavailableTaskIds || []) if (projectionOrder.accept(id, ticket)) retireTaskCard(id);
    }
    state.taskHistoryCursor = page.nextCursor || null;
    state.taskHistoryHasMore = Boolean(page.hasMore);
  } catch (error) {
    if (!isCancellation(error)) toast(`加载较早任务失败：${friendlyError(error)}`, true);
  } finally {
    if (scope.current()) {
      state.taskHistoryLoading = false; renderChatTimeline();
      container.scrollTop = top + container.scrollHeight - height;
    }
  }
}

async function loadOlderChatMessages() {
  const scope = sessionScope;
  const api = scopedApi(scope);
  const before = Number(state.chatTimelineOldestSequence) || 0;
  if (!before || state.chatTimelineLoadingOlder) return;
  const container = $("#chat-messages");
  const previousHeight = container.scrollHeight;
  const previousTop = container.scrollTop;
  state.chatTimelineLoadingOlder = true;
  renderChatTimeline();
  try {
    const result = await api(
      `/api/timeline?entry_type=chat_message&before=${encodeURIComponent(before)}&limit=500`,
    );
    scope.assertCurrent();
    const items = Array.isArray(result.items) ? result.items : [];
    items.forEach((entry) => ingestTimelineEntry(entry, false, false));
    const oldest = Number(result.oldestSequence) || 0;
    if (oldest) state.chatTimelineOldestSequence = oldest;
    state.chatTimelineHasOlder = Boolean(result.hasMore);
  } catch (error) {
    if (isCancellation(error)) return;
    toast(`加载更早消息失败：${friendlyError(error)}`, true);
  } finally {
    if (!scope.current()) return;
    state.chatTimelineLoadingOlder = false;
    renderChatTimeline();
    container.scrollTop = previousTop + container.scrollHeight - previousHeight;
  }
}

async function executeChatMessage(
  message,
  form = $("#chat-form"),
  attachments = [],
  skillTrial,
  onAccepted,
  onCanceled,
  continuationTaskId,
  skillChoice,
  contextOverride,
  digestSelection,
) {
  if (state.conversationBlocked || state.hostChanging || state.conversation?.activeId &&
      (form.inert || state.hostBlocked || (state.turnNeedsReview && !contextOverride))) {
    const reason = state.hostChanging ? "host_changing" :
      state.conversationBlocked ? "conversation_blocked" :
      state.hostBlocked ? "host_blocked" :
      state.turnNeedsReview && !contextOverride ? "turn_needs_review" : "form_inert";
    const text = state.hostChanging ? "正在切换宿主，请稍候再发送。" :
      state.conversationBlocked ? "会话状态尚未确认，请刷新后再发送。" :
      state.hostBlocked ? "当前宿主未加入此会话或暂不可用，请切换宿主后再发送。" :
      state.turnNeedsReview && !contextOverride ? "草稿的原文或事项已变化，请先重新选择。" :
      "当前正在处理上一操作，请稍候再发送。";
    markWorkspaceTiming("send_blocked", {status: reason});
    reportClientDiagnostic({event: "send_blocked", reason});
    toast?.(text, true, "send-blocked");
    return;
  }
  const scope = sessionScope;
  const api = scopedApi(scope);
  dismissTerminalLiveMessages();
  if (state.conversation?.activeId) {
    scope.replace("conversation-read").dispose();
    conversations.clearSendError();
    state.localMessages.clear();
  }
  const original = state.conversation;
  const idempotencyKey = crypto.randomUUID();
  markWorkspaceTiming("send", {requestId:idempotencyKey});
  const local = messageElement({
    role: "user",
    text: state.conversation?.activeId ? publicCommand(message) : message,
    images: state.conversation?.activeId ? [] : attachments,
    skillChoice,
  });
  setTimelineNode(local, {
    key: `local:${idempotencyKey}`,
    createdAt: new Date().toISOString(),
    order: Number.MAX_SAFE_INTEGER - 1,
  });
  state.localMessages.set(idempotencyKey, local);
  renderChatTimeline();
  scrollChat({force:true});
  setBusy(form, true);
  const live = ensureLiveMessage(idempotencyKey);
  live.requestMessage = message;
  live.requestSkillTrial = skillTrial ? {...skillTrial} : undefined;
  renderSkillTrialStatus(document, live, skillTrial, true);
  addLiveProgress(idempotencyKey, "正在连接智能体", "active");
  try {
    const choices = state.hostChoices;
    if (state.hostCapabilities && ((!state.conversation?.activeId && attachments.length && !state.hostCapabilities.includes("attachments"))
        || (skillTrial && !state.hostCapabilities.includes("skill_trial")))) {
      throw new Error("当前宿主尚未开放该输入，请选择支持图片或技能试用的宿主。");
    }
    if (!continuationTaskId && (!choices?.default_instance_id || choices.default_unavailable)) throw new Error("请先选择可用的默认宿主。");
    const hostSelection = continuationTaskId ? {continuationTaskId}
      : {instanceId:choices.default_instance_id, expectedRevision:choices.revision};
    if (!skillTrial && !continuationTaskId) {
      const context = await conversations.turn.prepare(contextOverride);
      scope.assertCurrent();
      if (original?.capabilities?.unified && (original.revision !== state.conversation?.revision ||
          original.activeId !== state.conversation?.activeId || original.epoch !== state.conversation?.epoch))
        throw Object.assign(Error("会话已变更"), {code:"CONVERSATION_CHANGED"});
      Object.assign(hostSelection, conversationSelection(original, context));
      if (digestSelection) hostSelection.conversation.digestSelection = digestSelection;
    }
    await consumeChatStream({ message, idempotencyKey, attachments, skillTrial, skillChoice, hostSelection, onAccepted, onCanceled });
    scope.assertCurrent();
    if (state.conversation?.activeId) {
      if (skillTrial || continuationTaskId) {
        state.localMessages.delete(idempotencyKey);
        if (continuationTaskId) await loadTaskDetail(continuationTaskId);
        else toast("试用结束，可在助手草稿中核对试用记录。");
        return;
      }
      if (state.conversation.create) {
        conversations.directory.created();
        await enterWorkspace(state.account);
        return;
      }
      if (!contextOverride) await conversations.turn.sent(idempotencyKey);
      state.localMessages.delete(idempotencyKey);
      lifecycle.clearTimer(state.chatTimer);
      await conversations.refresh();
    } else scheduleChatRefresh(500, 1);
  } catch (error) {
    if (!scope.current() || (isCancellation(error) && !state.conversation?.activeId)) return;
    if (!skillTrial && !continuationTaskId && state.webPage && state.conversation?.create) {
      const receipt=await api("/api/conversations",{method:"POST",csrf:true,
        body:{desktop:1,action:"birthReceipt",requestKey:idempotencyKey}}).catch(()=>null);
      if (!scope.current()) return;
      if (receipt?.id) {
        conversations.directory.created();
        await enterWorkspace(state.account);
        if (receipt.state==="stopped") toast("会话已建立，首轮已停止。请核对后再发送。",true);
        return;
      }
    }
    if (error.code === "HOST_REVISION_CONFLICT" || error.code === "CONVERSATION_CHANGED") {
      if (original?.capabilities?.unified && !skillTrial && !continuationTaskId && !state.hostChanging) {
        if (!contextOverride && original.activeId === state.conversation?.activeId && original.epoch === state.conversation?.epoch) {
          const input = form.elements.message;
          if (!input.value) input.value = message;
          if (!state.composerAttachments.length) state.composerAttachments = attachments;
          renderComposerAttachments();
          if (skillChoice && !state.composerSkillChoice) state.composerSkillChoice = skillChoice;
        }
        conversations.directory.saveDraft(original);
        await enterWorkspace(state.account);
        toast("会话或入口已更新，本次未发送。请回到原会话核对。", true);
        return;
      }
      if (await reloadHostWorkspace(contextOverride ? {} : {message, attachments, skillTrial, skillChoice})) {
        const reason = error.code === "CONVERSATION_CHANGED"
          ? "会话已更新，草稿未发送。请核对会话后再发送。" : friendlyError(error);
        toast(reason, true, "host-default");
      }
      return;
    }
    if (state.conversation?.activeId) {
      conversations.failSend(idempotencyKey, contextOverride ? "" : message, error, friendlyError(error));
      if (attachments.length && !state.composerAttachments.length && error.code === "INVALID_REQUEST") {
        state.composerAttachments = attachments;
        renderComposerAttachments();
      }
      if (skillChoice && !state.composerSkillChoice && form.elements.message.value === message) {
        void skillPicker.expand(skillChoice);
      }
      return;
    }
    if (!error.rendered) {
      if (skillChoice && error.status >= 400 && error.status < 500 && !form.elements.message.value) {
        form.elements.message.value = message;
        state.composerAttachments = attachments;
        renderComposerAttachments();
        void skillPicker.expand(skillChoice);
      }
      const text = skillChoice && error.code === "INVALID_REQUEST"
        ? "请核对助手版本、模式、来源和输入内容，再重新发送。" : friendlyError(error);
      renderRunFailure(
        error.runId || idempotencyKey,
        text,
        error.safeToRetry === true,
        message,
        attachments,
        skillTrial,
        undefined,
        onAccepted,
        onCanceled,
        undefined,
        skillChoice,
      );
      toast(text, true, error.code || "chat-failed");
    }
  } finally {
    if (!scope.current()) return;
    setBusy(form, false);
    conversations.sync();
    renderComposerTrial();
    form.elements.message?.focus();
  }
}

function scheduleChatRefresh(delay, attempts) {
  const scope = sessionScope;
  lifecycle.clearTimer(state.chatTimer);
  state.chatTimer = sessionScope.timeout(async () => {
    await loadChat();
    if (scope.current() && attempts > 1) scheduleChatRefresh(1800, attempts - 1);
  }, delay);
}

function reconcileOriginChatMessage(entry, render = true) {
  if (!entry?.text) return;
  const messageKey = String(entry.message_key || "");
  if (entry.role === "user") {
    const images = timelineEntryImages(entry);
    if (!entry.entry_id) return;
    const localPrefix = "workspace:user:";
    if (messageKey.startsWith(localPrefix)) {
      state.localMessages.delete(messageKey.slice(localPrefix.length));
    }
    // Closed queries never enter Gateway history. The same text in that
    // history belongs to a separate user message, not this timeline receipt.
    if (!messageKey.startsWith("workspace:quick-query:user:")) removeMatchingHistoryMessage(entry);
    let item = state.syncedMessages.get(entry.entry_id);
    if (!item) {
      item = messageElement({
        role: "user",
        text: entry.text,
        images,
        skillChoice: entry.payload?.skillChoice,
        timestamp: entry.created_at,
        sourceLabel: entry.source?.host?.display_name,
      });
      state.syncedMessages.set(entry.entry_id, item);
    }
    if (entry.workLogRecovery || item.workLogRecovery) renderWorkLogRecovery(item, entry.workLogRecovery);
    item.dataset.messageKey = messageKey;
    setTimelineNode(item, {
      key: `timeline:${entry.entry_id}`,
      createdAt: entry.created_at,
      order: Number(entry.sequence) || 0,
    });
    if (render) renderChatTimeline();
    return;
  }
  if (entry.role !== "assistant") return;
  const failurePrefix = "workspace:assistant:error:";
  const finalPrefix = "workspace:assistant:";
  const failed = messageKey.startsWith(failurePrefix);
  const dispatchMeta = entry.payload?.workspaceDispatch;
  const dispatchRunId =
    typeof dispatchMeta?.runId === "string" ? dispatchMeta.runId.trim() : "";
  const runId = failed
    ? (dispatchRunId || messageKey.slice(failurePrefix.length))
    : messageKey.startsWith(finalPrefix)
      ? messageKey.slice(finalPrefix.length)
      : "";
  const activeStream = state.activeStreams.get(runId);
  if (activeStream) {
    if (!activeStream.terminal) {
      activeStream.terminal = true;
      activeStream.timelineCompleted = true;
      if (failed) {
        const canRetry = ["failed_before_accept", "expired", "canceled"].includes(
          dispatchMeta?.state,
        );
        renderRunFailure(
          runId,
          entry.text,
          canRetry,
          activeStream.requestMessage,
          activeStream.requestAttachments,
          activeStream.requestSkillTrial,
          entry.payload?.skillTrial,
          activeStream.onAccepted,
          activeStream.onCanceled,
          dispatchMeta?.waitingTaskId,
          activeStream.requestSkillChoice,
        );
      } else {
        activeStream.onAccepted?.();
        handleChatDelta({ runId, state: "final", text: entry.text, skillTrial: entry.payload?.skillTrial,
          hostType:entry.source?.hostType, instanceId:entry.source?.host?.instance_id });
      }
      activeStream.controller.abort();
    }
    return;
  }
  const restoredLive = state.liveMessages.get(runId);
  if (!entry.entry_id) {
    if (restoredLive?.item?.isConnected && !failed) {
      restoredLive.item.remove();
      state.liveMessages.delete(runId);
    }
    return;
  }
  removeMatchingHistoryMessage(entry);
  let item = state.syncedMessages.get(entry.entry_id);
  if (restoredLive?.item?.isConnected) {
    if (!item && failed && restoredLive.item.classList.contains("failed")) {
      item = restoredLive.item;
      state.syncedMessages.set(entry.entry_id, item);
      state.liveMessages.delete(runId);
    } else {
      restoredLive.item.remove();
      state.liveMessages.delete(runId);
    }
  }
  if (!item) {
    item = messageElement({
      role: "assistant",
      text: entry.text,
      timestamp: entry.created_at,
      source: entry.source,
    });
    if (failed) item.classList.add("failed");
    if (failed && dispatchMeta?.state === "result_unknown") {
      appendWaitingTaskButton(item, dispatchMeta.waitingTaskId);
    }
    state.syncedMessages.set(entry.entry_id, item);
    renderSkillTrialStatus(document, {item}, entry.payload?.skillTrial);
  }
  setTimelineNode(item, {
    key: `timeline:${entry.entry_id}`,
    createdAt: entry.created_at,
    order: Number(entry.sequence) || 0,
  });
  if (render) renderChatTimeline();
}

function timelineEntryImages(entry) {
  return timelineEntryMedia(entry);
}

function removeMatchingHistoryMessage(entry) {
  const targetHash = textHash(entry.text);
  const targetAt = parseTimestampMilliseconds(entry.created_at);
  for (const [key, item] of state.historyMessages) {
    if (
      item.dataset.messageRole !== String(entry.role || "") ||
      item.dataset.messageTextHash !== targetHash
    ) {
      continue;
    }
    const historyAt = Number(item.dataset.timelineAt);
    if (
      Number.isFinite(targetAt) &&
      Number.isFinite(historyAt) &&
      Math.abs(historyAt - targetAt) > 5 * 60 * 1000
    ) {
      continue;
    }
    state.historyMessages.delete(key);
    return;
  }
}

function appendWaitingTaskButton(container, taskId) {
  if (typeof taskId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(taskId)) return;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary";
  button.textContent = "查看原任务";
  button.addEventListener("click", async () => {
    if (await switchView("tasks") !== false) await loadTaskDetail(taskId, {fromWaiting: true});
  });
  container.append(button);
}

function renderWorkLogRecovery(item, recovery) {
  item.workLogRecovery?.remove();
  delete item.workLogRecovery;
  const label = {
    waiting: "当天的工作日志仍在等你核对。",
    waiting_status: "原工作日志填写卡仍在等待本人填写，本次没有新建或提交。",
    ambiguous: "当天有多个工作日志任务，请在任务列表中核对。",
    changed: "原填写卡已关闭或内容有变动，请在任务列表中核对最新状态。",
    expired: "原填写卡已过期，请在任务列表中核对。",
    unknown: "原提交结果未知，请先核对业务记录，避免重复提交。",
    unavailable: "无法确认原填写卡的权限或状态，请在任务列表中核对。",
  }[recovery?.state];
  if (typeof label !== "string") return;
  const note = document.createElement("div");
  note.textContent = label;
  if (recovery.state === "waiting") appendWaitingTaskButton(note, recovery.taskId);
  item.append(note);
  item.workLogRecovery = note;
}

function renderRunFailure(
  runId,
  text,
  canRetry,
  requestMessage,
  requestAttachments = [],
  requestSkillTrial,
  trialReceipt,
  onAccepted,
  onCanceled,
  waitingTaskId,
  requestSkillChoice,
) {
  const live = ensureLiveMessage(runId);
  live.item.classList.add("failed");
  live.text.textContent = text;
  live.actions.replaceChildren();
  addLiveProgress(runId, waitingTaskId ? "智能体回复未确认" : "处理未完成", "failed");
  renderSkillTrialStatus(document, live, trialReceipt || requestSkillTrial);
  if (waitingTaskId) {
    appendWaitingTaskButton(live.actions, waitingTaskId);
  } else if (canRetry && requestMessage) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "secondary retry-command";
    retry.textContent = "重新发送";
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      await executeChatMessage(
        requestMessage,
        $("#chat-form"),
        requestAttachments,
        requestSkillTrial,
        onAccepted,
        onCanceled,
        undefined,
        requestSkillChoice,
      );
    });
    live.actions.append(retry);
  }
  scrollChat();
}

function attachDispatchCancel(runId, dispatchId, stopGeneration = false) {
  if (!runId || !dispatchId) return;
  const live = ensureLiveMessage(runId);
  if (live.cancelDispatchId === dispatchId && live.stopGeneration === stopGeneration && live.actions.querySelector(".cancel-dispatch")) {
    return;
  }
  live.cancelDispatchId = dispatchId;
  live.stopGeneration = stopGeneration;
  const cancelTrial = state.activeStreams.get(runId)?.onCanceled;
  live.actions.replaceChildren();
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.className = "secondary retry-command cancel-dispatch";
  cancel.textContent = stopGeneration ? "停止生成回复" : "取消本次请求";
  cancel.addEventListener("click", async () => {
    cancel.disabled = true;
    try {
      const receipt = await api(
        `/api/chat/dispatches/${encodeURIComponent(dispatchId)}/${stopGeneration ? "stop-generation" : "cancel"}`,
        { method: "POST", body: {}, csrf: true },
      );
      if (state.liveMessages && state.liveMessages.get(runId) !== live) return;
      if (stopGeneration) {
        const labels = {stopped: "已停止生成回复", completed: "回复已完成", unknown: "原运行状态待核对"};
        addLiveProgress(runId, labels[receipt.runState] || "原运行状态待核对", "active");
      } else {
        cancelTrial?.();
        addLiveProgress(runId, "已取消等待", "failed");
      }
    } catch (error) {
    if (isCancellation(error)) return;
      cancel.disabled = false;
      toast(friendlyError(error), true, `dispatch:${dispatchId}:cancel`);
    }
  });
  live.actions.append(cancel);
}

function dismissTerminalLiveMessages() {
  state.liveMessages.forEach((live, runId) => {
    if (!live?.item?.classList.contains("failed")) return;
    live.item.remove();
    state.liveMessages.delete(runId);
  });
}

function agentFailureMessage(value, safeToRetry, state) {
  const text = String(value || "").trim();
  if (state === "aborted" && text) return text;
  if (state === "aborted" && safeToRetry) {
    return "智能体处理已停止，尚未调用业务工具，可以安全地重新发送。";
  }
  if (state === "aborted") {
    return "智能体处理已停止；请先核对业务系统状态再决定是否重试。";
  }
  const networkFailure =
    /network|connection|econnreset|before producing a reply/i.test(text);
  if (networkFailure && safeToRetry) {
    return "智能体网络连接中断，尚未调用业务工具。可安全地重新发送这条指令。";
  }
  if (networkFailure) {
    return "智能体网络连接中断。由于任务已经开始调用业务工具，请先查看任务状态再决定是否重试。";
  }
  return text || "智能体未能完成本次处理。";
}

function scrollChat(options) {
  readingScroll?.update(options);
}

function addVisibleSkillCards() {
  // The central history cursor gives the lower time bound of the loaded pages.
  const since = state.unifiedHistory && state.historyHasMore
    ? parseTimestampMilliseconds(state.historyCursor?.createdAt) : -Infinity;
  let added = false;
  for (const event of state.recentSkillEvents) {
    state.skillCards.get(event.event_id)?.updateLastRead?.(event.last_read, event.read_summary);
    if (event.event_id && !state.skillCards.has(event.event_id) &&
        parseTimestampMilliseconds(event.created_at) >= since) {
      state.skillCards.set(event.event_id, renderSkillCard(event));
      added = true;
    }
  }
  return added;
}

async function hydrateSkillCards() {
  if (state.skillHistoryRead) return state.skillHistoryRead;
  const scope = sessionScope;
  const account = state.account;
  if (!account || !state.currentLoaded) return;
  const read = scopedApi(scope)("/api/skills/history").then(result => {
    if (!scope.current() || state.account !== account || !Array.isArray(result.items)) return;
    state.recentSkillEvents = result.items;
    if (addVisibleSkillCards()) {
      const reading = readingScroll?.snapshot();
      renderChatTimeline();
      if (reading) readingScroll?.restore(reading);
    }
    return state.recentSkillEvents;
  }).catch(() => { /* Keep the last known events and retry on the next reconciliation. */ });
  state.skillHistoryRead = read;
  try { return await read; }
  finally { if (state.skillHistoryRead === read) state.skillHistoryRead = null; }
}

function retireTaskCard(taskId) {
  retireTaskCardControllers(taskId);
  for (const [key, card] of state.taskCards) {
    if (card.dataset.taskId !== taskId) continue;
    card.remove(); state.taskCards.delete(key); state.taskCardMeta.delete(key);
  }
  state.taskFeedback.delete(taskId);
  for (const [key, model] of state.actionableGroups) {
    if (model.group?.sourceTaskId === taskId) state.actionableGroups.delete(key);
  }
  if (state.selectedTaskId === taskId) {
    state.taskDetailRequest += 1;
    viewScope.replace("task-detail");
    $("#task-detail").replaceChildren(emptyState("此任务已不可访问。"));
    delete $("#task-detail").dataset.taskId;
  }
}

function scheduleTaskSync(taskId, eventType) {
  if (!taskId) return;
  projectionOrder.invalidate(taskId);
  projectionQueue.enqueue(taskId);
  todayPanel.schedule();
  lifecycle.clearTimer(state.taskListTimer);
  state.taskListTimer = sessionScope.timeout(() => loadTasks({automatic:true}), 260);
  if (["task.operation.failed", "task.operation.outcome_unknown"].includes(eventType)) {
    toast(eventType === "task.operation.outcome_unknown" ? "一项业务操作的最终结果需要核对。" : "一项业务操作执行失败。",
      true, `task:${taskId}:failure`);
  }
}

async function loadTasks(options = {}) {
  await taskSearch.load(options);
}

async function loadTaskDetail(taskId, {fromWaiting = false} = {}) {
  if (state.taskPanel !== 'records') selectTaskPanel('records', {load:false});
  const scope = viewScope.replace("task-detail");
  const api = scopedApi(scope);
  state.selectedTaskId = taskId;
  const detailRequest = ++state.taskDetailRequest;
  renderTasks();
  const detail = $("#task-detail");
  detail.classList.remove("mobile-empty");
  const preserveDetail = detail.dataset.taskId === taskId && detail.querySelector(".detail-heading");
  if (!preserveDetail) detail.replaceChildren(emptyState("正在读取任务"));
  try {
    const ticket = projectionOrder.begin();
    const result = await api(`/api/tasks/${encodeURIComponent(taskId)}${fromWaiting ? "?from=waiting" : ""}`);
    scope.assertCurrent();
    if (state.selectedTaskId === taskId && detailRequest === state.taskDetailRequest) {
      if (projectionOrder.accept(taskId, ticket)) {
        upsertTaskCard(result, { render: false });
        renderChatTimeline();
        renderTaskDetail(result);
        const view = state.conversation;
        if (view?.capabilities?.unified && view.access === "active" &&
            ["waiting_user","active","running","outcome_unknown"].includes(result.task?.status)) {
          const binding = {taskId, conversationId:view.activeId, epoch:view.epoch, expectedRevision:view.revision};
          const info = await api("/api/conversations", {method:"POST", csrf:true,
            body:{action:"taskSources", ...binding}}).catch(() => null);
          if (scope.current() && state.selectedTaskId === taskId && detailRequest === state.taskDetailRequest &&
              info?.source && info.source.cid !== view.activeId && state.conversation?.revision === view.revision)
            renderTaskDetail(result, {...info.source, binding});
        }
      }
      else scope.timeout(() => loadTaskDetail(taskId), 80);
    }
  } catch (error) {
    if (isCancellation(error)) return;
    if (detailRequest === state.taskDetailRequest) {
      if (preserveDetail && (!error.status || error.status >= 500)) toast(friendlyError(error), true, `task:${taskId}:refresh`);
      else {
        detail.replaceChildren(emptyState(friendlyError(error)));
        delete detail.dataset.taskId;
      }
    }
  }
}

async function submitSkillFeedback(eventId, payload) {
  const scope = sessionScope;
  const result = await scopedApi(scope)(`/api/skills/history/${encodeURIComponent(eventId)}/feedback`,
    {method: "POST", body: payload, csrf: true});
  scope.assertCurrent();
  return result;
}

async function submitTaskFeedback(taskId, payload) {
  const scope = sessionScope;
  const result = await scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}/feedback`,
    {method: "POST", body: payload, csrf: true});
  scope.assertCurrent();
  return result;
}

async function prepareTargets(sourceTaskId, payload) {
  const scope = sessionScope;
  const ticket = projectionOrder.begin();
  markWorkspaceTiming("selection_sent", {requestId: payload.requestKey});
  const batch = Array.isArray(payload.targetKeys) && payload.targetKeys.length > 1;
  if (batch) markWorkspaceTiming("batch_selection_sent", {requestId:payload.requestKey, taskId:sourceTaskId});
  const result = await scopedApi(scope)(`/api/tasks/${encodeURIComponent(sourceTaskId)}/prepare-selection`,
    { method: "POST", body: payload, csrf: true, timeoutMs: 30000 }).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("selection_failed", {requestId:payload.requestKey, taskId:sourceTaskId, status:"failed"}); throw error;
    });
  scope.assertCurrent();
  if (typeof result?.taskId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId)) {
    throw new Error("办理准备的受理状态尚未确认，请恢复本次准备。");
  }
  markWorkspaceTiming("selection_queued", {requestId: payload.requestKey, runId: result.commandKey, taskId: result.taskId});
  if (batch) markWorkspaceTiming("batch_selection_queued", {requestId:payload.requestKey, taskId:result.taskId});
  if (result.detail) {
    if (projectionOrder.accept(result.detail.task?.task_id, ticket)) upsertTaskCard(result.detail);
  }
  if (result.taskId) scheduleTaskSync(result.taskId, "task.prepare.requested");
  return result;
}

async function probeOaPendingRecovery(taskId, payload) {
  const scope = sessionScope;
  markWorkspaceTiming("recovery_probe_sent", {requestId:payload.requestKey, taskId});
  const result = await scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}/oa-pending-recovery/probe`,
    {method:"POST", body:payload, csrf:true, timeoutMs:30000}).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("recovery_probe_failed", {requestId:payload.requestKey, taskId, status:"failed"}); throw error;
    });
  scope.assertCurrent();
  if (result?.canExecute === false && ["verified_complete", "unresolved_still_pending", "blocked"].includes(result.status)) {
    markWorkspaceTiming("recovery_probe_received", {requestId:payload.requestKey, taskId, status:result.status});
  }
  return result;
}

async function queryOaBatchRemaining(taskId,payload) {
  const scope=sessionScope, ticket=projectionOrder.begin();
  markWorkspaceTiming('quick_query_sent',{requestId:payload.requestKey,taskId});
  try {
    const result=await scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}/oa-batch-remaining/query`,
      {method:'POST',body:payload,csrf:true,timeoutMs:30000});
    scope.assertCurrent();
    if(typeof result?.taskId!=='string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId)) throw new Error('查询受理状态尚未确认，请恢复同一次查询。');
    markWorkspaceTiming('quick_query_queued',{requestId:payload.requestKey,taskId:result.taskId});
    if(result.detail && projectionOrder.accept(result.detail.task?.task_id,ticket)) upsertTaskCard(result.detail);
    scheduleTaskSync(result.taskId,'task.queued');
    return result;
  } catch(error) {
    if(scope.current() && !isCancellation(error)) markWorkspaceTiming('quick_query_failed',{requestId:payload.requestKey,taskId,status:'failed'});
    throw error;
  }
}

async function prepareOaPendingRecovery(taskId, payload) {
  const scope = sessionScope;
  markWorkspaceTiming("recovery_prepare_sent", {requestId:payload.requestKey, taskId});
  const result = await scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}/oa-pending-recovery/prepare`,
    {method:"POST", body:payload, csrf:true, timeoutMs:30000}).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("recovery_prepare_failed", {requestId:payload.requestKey, taskId, status:"failed"}); throw error;
    });
  scope.assertCurrent();
  if (result?.canExecute === false && result.originalTaskId === taskId
      && ["prepared", "existing", "verified_complete"].includes(result.status)) {
    markWorkspaceTiming("recovery_prepare_received", {requestId:payload.requestKey, taskId:result.taskId, status:result.status});
  }
  if (["prepared", "existing"].includes(result?.status) && typeof result.taskId === "string"
      && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId) && result.taskId !== taskId) {
    scheduleTaskSync(result.taskId, "task.prepare.requested");
  }
  return result;
}

async function queryOaPending(payload) {
  const scope = sessionScope;
  const ticket = projectionOrder.begin();
  markWorkspaceTiming("quick_query_sent", {requestId: payload.requestKey});
  const result = await scopedApi(scope)("/api/actions/oa-pending-query", {method:"POST", body:payload, csrf:true, timeoutMs:30000}).catch(error => {
    if (scope.current() && !isCancellation(error)) markWorkspaceTiming("quick_query_failed", {requestId:payload.requestKey, status:"failed"}); throw error;
  });
  scope.assertCurrent();
  if (typeof result?.taskId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId)) {
    throw new Error("查询受理状态尚未确认，请恢复本次查询。");
  }
  if (payload.userMessage !== undefined) {
    const entry = result.userMessage;
    if (entry?.entry_type !== "chat_message" || entry.role !== "user" || entry.text !== payload.userMessage
        || entry.source?.is_origin !== true || typeof entry.entry_id !== "string"
        || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(entry.entry_id)
        || !Number.isSafeInteger(entry.sequence) || entry.sequence < 1
        || (entry.task_id != null && entry.task_id !== result.taskId)) {
      throw new Error("原消息保存状态尚未确认，请恢复本次查询。");
    }
    // A direct receipt is only one timeline entry. SSE still owns the cursor
    // so accepting it cannot skip messages or events committed before it.
    ingestTimelineEntry(entry, true, false);
  }
  markWorkspaceTiming("quick_query_queued", {requestId:payload.requestKey, taskId:result.taskId});
  if (result.detail && projectionOrder.accept(result.detail.task?.task_id, ticket)) upsertTaskCard(result.detail);
  if (result.taskId) scheduleTaskSync(result.taskId, "task.prepare.requested");
  return result;
}

async function continueTask(task, button, source) {
  if (source) {
    if (button.disabled || state.hostChanging || state.conversationBlocked || state.activeStreams.size) return;
    const scope = sessionScope, view = state.conversation, binding = source.binding;
    if (view?.activeId !== binding.conversationId || view.revision !== binding.expectedRevision ||
        view.epoch !== binding.epoch || binding.taskId !== task.task_id || state.selectedTaskId !== task.task_id)
      return toast("会话或事项已变更，请刷新后重新选择。", true);
    button.disabled = true;
    try {
      if (source.kind === "existing") {
        if (await switchView("chat") !== false && scope.current() && state.conversation?.revision === view.revision)
          await conversations.directory.navigate({id:source.cid, epoch:source.epoch});
        return;
      }
      if (source.kind !== "candidate" || !confirm("将「" + source.title + "」接入「" +
          (view.activeDirectory?.title || "当前会话") + "」？已获准的入口将可查看这一步。接入后仍需" + source.action + "，不会自动提交。")) return;
      const result = await scopedApi(scope)("/api/conversations", {method:"POST", csrf:true,
        body:{action:"taskClaim", ...binding, key:source.key}});
      if (!result?.saved) throw Error();
      if (await switchView("chat") !== false && scope.current()) await conversations.refresh();
      if (scope.current()) toast(state.conversation?.activeId === binding.conversationId ?
        "已接入原事项，请在卡片中核对。" : "已接入原会话。当前会话已变更，请从事项记录返回。");
    } catch {
      if (scope.current()) toast("未能确认关联结果，请刷新原事项核对。此次关联不会提交业务。", true);
    } finally {button.disabled = false;}
    return;
  }
  if (state.conversation?.capabilities?.unified && !state.conversation.activeId) return;
  if (state.conversation?.activeId) return conversations.continueTask(task.task_id, button);
  const scope = sessionScope;
  const api = scopedApi(scope);
  if (!task?.task_id || button.disabled) return;
  button.disabled = true;
  try {
    const result = await api(
      `/api/tasks/${encodeURIComponent(task.task_id)}/continue`,
      { method: "POST", body: {}, csrf: true },
    );
    scope.assertCurrent();
    if (await switchView("chat") === false) return;
    await executeChatMessage(result.message, $("#chat-form"), [], undefined, undefined, undefined, task.task_id);
  } catch (error) {
    if (isCancellation(error)) return;
    toast(friendlyError(error), true, `task:${task.task_id}:continue`);
  } finally {
    button.disabled = false;
  }
}

async function loadEndpoints() {
  const scope = viewScope.replace("endpoints");
  const api = scopedApi(scope);
  const body = $("#endpoint-list");
  void loadTelegramLinks({container:$("#telegram-links"), api, scope, document,
    onError:error => { if (scope.current()) toast(friendlyError(error),true); }});
  try {
    const result = await api("/api/endpoints");
    scope.assertCurrent();
    body.replaceChildren();
    result.items.forEach((endpoint) => {
      const row = document.createElement("tr");
      const label = endpoint.display_label;
      row.innerHTML = `
        <td></td>
        <td>${endpointType(endpoint.client_type)}</td>
        <td><span class="state-label"><span class="status-dot ${endpoint.state === "active" ? "online" : "offline"}"></span>${endpoint.state === "active" ? "有效" : "已停用"}</span></td>
        <td>${formatTime(endpoint.last_seen_at)}</td>`;
      row.firstElementChild.textContent = label;
      body.append(row);
    });
    if (result.items.length === 0) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.colSpan = 4;
      cell.append(emptyState("暂无关联端点"));
      row.append(cell);
      body.append(row);
    }
  } catch (error) {
    if (isCancellation(error)) return;
    toast(friendlyError(error), true);
  }
}

function openConversationStream() {
  if (!state.account || state.conversationBlocked || !state.conversation?.capabilities?.unified) return;
  if (typeof globalThis.EventSource !== "function") return;
  const scope = sessionScope.replace("conversation-stream");
  lifecycle.clearTimer(state.conversationReconnectTimer);
  state.conversationReconnectTimer = null;
  state.conversationEventSource?.close();
  const params = new URLSearchParams();
  if (Number.isSafeInteger(state.conversation?.revision)) params.set("knownRevision", String(state.conversation.revision));
  if (state.conversation?.activity) params.set("knownActivity", String(state.conversation.activity));
  if (state.webPage) params.set("webPage", state.webPage);
  const source = new EventSource(`/api/conversations/stream?${params.toString()}`);
  scope.defer(() => {
    source.close();
    if (state.conversationEventSource === source) {
      state.conversationEventSource = null;
      state.conversationStreamOpen = false;
    }
  });
  source.onopen = () => {
    if (!scope.current() || state.conversationEventSource !== source) return;
    state.conversationStreamOpen = true;
    state.conversationReconnectFailures = 0;
  };
  source.addEventListener("head", (event) => {
    if (!scope.current() || state.conversationEventSource !== source) return;
    let head;
    try { head = JSON.parse(event.data || "{}"); } catch { return; }
    conversations.broadcastHead?.(head);
    void conversations.handleHeadEvent?.(head);
  });
  const reconnect = (planned) => {
    if (!scope.current() || state.conversationEventSource !== source) return;
    source.close();
    state.conversationEventSource = null;
    state.conversationStreamOpen = false;
    lifecycle.clearTimer(state.conversationReconnectTimer);
    const delay = planned ? 0 : Math.min(10000, 500 * 2 ** Math.min(state.conversationReconnectFailures || 0, 5));
    state.conversationReconnectFailures = planned ? 0 : (state.conversationReconnectFailures || 0) + 1;
    state.conversationReconnectTimer = sessionScope.timeout(openConversationStream, delay);
  };
  source.addEventListener("reconnect", () => reconnect(true));
  source.onerror = () => reconnect(false);
  state.conversationEventSource = source;
}

function startWorkspaceObservers() {
  lifecycle.clearTimer(state.timelineReconcileTimer);
  lifecycle.clearTimer(state.conversationPollTimer);
  lifecycle.clearTimer(state.clientVersionTimer);
  lifecycle.clearTimer(state.gatewayStatusTimer);
  state.gatewayStatusPolling = true;
  state.timelineReconcileTimer = sessionScope.interval(() => {
    if (document.visibilityState === "hidden") return;
    if (state.conversationStreamOpen) return;
    reconcileTimeline();
  }, 15000);
  if (state.conversation?.capabilities?.unified) {
    openConversationStream();
    state.conversationPollTimer = sessionScope.interval(() => {
      if (state.conversationStreamOpen) return;
      void conversations.followSelection();
    }, 15000);
  }
  state.clientVersionTimer = sessionScope.interval(() => {
    if (document.visibilityState !== "hidden") checkClientVersion();
  }, 30000);
  loadGatewayStatus();
}

function stopWorkspaceObservers() {
  historyAutoload?.dispose(); historyAutoload = null;
  state.eventSource?.close();
  state.eventSource = null;
  state.conversationEventSource?.close();
  state.conversationEventSource = null;
  state.conversationStreamOpen = false;
  lifecycle.clearTimer(state.conversationReconnectTimer);
  lifecycle.clearTimer(state.conversationPollTimer);
  lifecycle.clearTimer(state.timelineReconnectTimer);
  lifecycle.clearTimer(state.gatewayStatusTimer);
  lifecycle.clearTimer(state.timelineReconcileTimer);
  lifecycle.clearTimer(state.clientVersionTimer);
  state.conversationReconnectTimer = null;
  state.conversationPollTimer = null;
  state.timelineReconnectTimer = null;
  state.gatewayStatusTimer = null;
  state.timelineReconcileTimer = null;
  state.clientVersionTimer = null;
  state.gatewayStatusPolling = false;
  state.timelineReconcileActive = false;
  state.clientVersionCheckActive = false;
}

let workspaceRefreshTimer = null;
function scheduleWorkspaceRefresh() {
  if (!state.account || document.visibilityState === "hidden") return;
  lifecycle.clearTimer(workspaceRefreshTimer);
  workspaceRefreshTimer = sessionScope.timeout(() => {
    workspaceRefreshTimer = null;
    refreshWorkspaceState();
  }, 150);
}

function refreshWorkspaceState() {
  if (!state.account || document.visibilityState === "hidden") return;
  inbox.refresh();
  reconcileTimeline();
  checkClientVersion();
  loadGatewayStatus();
  if (state.activeView === 'tasks' && state.taskPanel === 'watches') dailyDigestSettings.refresh();
  if (state.activeView === 'tasks' && state.taskPanel === 'today') todayPanel.resume();
  if (!state.eventSource) openTimelineStream();
  if (!state.conversationEventSource && state.conversation?.capabilities?.unified) openConversationStream();
}

async function reconcileTimeline() {
  if (state.conversationBlocked) return;
  if (state.conversation?.activeId || state.conversation?.capabilities?.unified) return conversations.refresh();
  const scope = sessionScope;
  const api = scopedApi(scope);
  if (!state.account || state.timelineReconcileActive) return;
  state.timelineReconcileActive = true;
  try {
    for (let page = 0; page < 3; page += 1) {
      const after = Math.max(Number(state.timelineCursor) || 0, 0);
      const result = await api(
        `/api/timeline?after=${encodeURIComponent(after)}&limit=200`,
      );
      scope.assertCurrent();
      const items = Array.isArray(result.items) ? result.items : [];
      items.forEach((entry) => ingestTimelineEntry(entry));
      if (items.length < 200) {
        state.timelineCursor = Math.max(
          state.timelineCursor,
          Number(result.cursor) || 0,
        );
        break;
      }
    }
  } catch {
  } finally {
    if (!scope.current()) return;
    state.timelineReconcileActive = false;
    if (state.currentLoaded && (state.unifiedHistory || state.legacyHistoryLoaded)) await hydrateSkillCards();
  }
}

async function checkClientVersion() {
  const scope = sessionScope;
  const api = scopedApi(scope);
  if (!CLIENT_VERSION || state.clientVersionCheckActive) return;
  state.clientVersionCheckActive = true;
  try {
    const result = await api("/api/client-version");
    scope.assertCurrent();
    const runActive = state.activeStreams.size > 0;
    const composing = state.hostChanging || state.composerSkillChoice || state.composerAttachments.length || state.hasTurnDraft ||
      $("#chat-form").elements.message.value;
    if (result.version && result.version !== CLIENT_VERSION && !runActive && !composing && canAutoReloadSkillEditor()) {
      location.reload();
    }
  } catch {
  } finally {
    if (!scope.current()) return;
    state.clientVersionCheckActive = false;
  }
}

function openTimelineStream() {
  if (!state.account || state.conversationBlocked || state.conversation?.activeId || state.conversation?.capabilities?.unified) return;
  const scope = sessionScope.replace("timeline-stream");
  lifecycle.clearTimer(state.timelineReconnectTimer);
  state.timelineReconnectTimer = null;
  state.eventSource?.close();
  const query = state.currentLoaded || state.timelineCursor
    ? `?after=${encodeURIComponent(state.timelineCursor)}`
    : "";
  const source = new EventSource(workspaceViewPath(`/api/timeline/stream${query}`, state.hostChoices?.default_instance_id));
  scope.defer(() => source.close());
  source.addEventListener("cursor", (event) => {
    if (!scope.current() || state.eventSource !== source) return;
    state.timelineCursor = Math.max(
      state.timelineCursor,
      Number(event.lastEventId) || 0,
    );
  });
  source.addEventListener("timeline", (event) => {
    if (!scope.current() || state.eventSource !== source) return;
    let payload = {};
    try {
      payload = JSON.parse(event.data || "{}");
    } catch {
      payload = {};
    }
    state.timelineCursor = Math.max(
      state.timelineCursor,
      Number(event.lastEventId) || Number(payload.sequence) || 0,
    );
    ingestTimelineEntry(payload);
  });
  source.onopen = () => {
    if (scope.current() && state.eventSource === source) state.timelineReconnectFailures = 0;
  };
  const reconnect = planned => {
    if (!scope.current() || state.eventSource !== source) return;
    source.close(); state.eventSource = null;
    lifecycle.clearTimer(state.timelineReconnectTimer);
    const delay = planned ? 0 : Math.min(10000, 250 * 2 ** Math.min(state.timelineReconnectFailures++, 6));
    state.timelineReconnectTimer = sessionScope.timeout(openTimelineStream, delay);
  };
  source.addEventListener("reconnect", () => reconnect(true));
  source.onerror = () => reconnect(false);
  state.eventSource = source;
}

function setBusy(form, busy) {
  [...form.querySelectorAll("button, input, textarea, select")].forEach((element) => {
    if (element.id === "workspace-host") {
      element.disabled = busy || Boolean(state.hostChanging) || !state.hostChoices?.items.some(item => item.selectable);
      return;
    }
    element.disabled = busy;
  });
}

function showAuthError(message) {
  $("#auth-error").textContent = message || "";
}

function friendlyError(error) {
  if (isCancellation(error)) return "";
  if (error.code === "GATEWAY_RUN_TIMEOUT_ABORTED") {
    return error.details?.hadToolActivity === true
      ? "智能体运行超时，已停止后续处理；任务已经调用业务工具，请先核对业务系统结果。"
      : "智能体运行超时，已安全中止；本次尚未调用业务系统，可以重新发送。";
  }
  const labels = {
    LOGIN_FAILED: "用户名或密码不正确。",
    LOGIN_RATE_LIMITED: "登录尝试过多，请稍后再试。",
    WORKSPACE_LINK_INVALID: "配对尚未完成或已经失效。",
    WORKSPACE_CONFLICT: "该身份或用户名已经绑定网页账号。",
    IDEMPOTENCY_PAYLOAD_MISMATCH:
      "同一次请求的内容发生变化，系统没有覆盖原请求。",
    WORKSPACE_HOST_QUEUE_CONVERSATION_LIMIT:
      "当前会话已有 3 条请求等待智能体受理，请稍后再发。",
    WORKSPACE_HOST_QUEUE_USER_LIMIT:
      "当前账号等待智能体受理的请求较多，请稍后再发。",
    HOST_DISPATCH_CANCEL_NOT_ALLOWED:
      "请求已经开始交给智能体，当前不能再取消等待。",
    GATEWAY_NOT_CONFIGURED: "智能体连接尚未配置。",
    WORKSPACE_RUN_IN_PROGRESS:
      "\u4e0a\u4e00\u6761\u7f51\u9875\u4efb\u52a1\u4ecd\u5728\u5904\u7406\uff0c\u672c\u6b21\u8bf7\u6c42\u6ca1\u6709\u6392\u961f\u3002",
    GATEWAY_RUN_TIMEOUT_ABORTED:
      "\u667a\u80fd\u4f53\u8fd0\u884c\u8d85\u65f6\uff0c\u5df2\u505c\u6b62\u540e\u7eed\u5904\u7406\u3002",
    GATEWAY_RUN_TIMEOUT_ABORT_UNCONFIRMED:
      "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u5df2\u505c\u6b62\u7ee7\u7eed\u6392\u961f\u3002",
    GATEWAY_SESSION_NOT_IDLE:
      "\u4e0a\u4e00\u6761\u667a\u80fd\u4f53\u4efb\u52a1\u672a\u80fd\u53ca\u65f6\u7ed3\u675f\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002",
    GATEWAY_SESSION_STATE_UNAVAILABLE:
      "\u6682\u65f6\u65e0\u6cd5\u786e\u8ba4\u667a\u80fd\u4f53\u4f1a\u8bdd\u662f\u5426\u7a7a\u95f2\uff0c\u8bf7\u7a0d\u540e\u518d\u8bd5\u3002",
    GATEWAY_START_STALLED_ABORTED:
      "\u667a\u80fd\u4f53\u81ea\u52a8\u6062\u590d\u540e\u4ecd\u672a\u80fd\u542f\u52a8\uff0c\u5df2\u5b89\u5168\u4e2d\u6b62\u3002",
    GATEWAY_START_STALLED_ABORT_UNCONFIRMED:
      "\u667a\u80fd\u4f53\u542f\u52a8\u72b6\u6001\u65e0\u6cd5\u786e\u8ba4\uff0c\u5df2\u505c\u6b62\u81ea\u52a8\u6062\u590d\u3002",
    GATEWAY_START_RECOVERY_BLOCKED_TOOL_ACTIVITY:
      "智能体启动异常，但本轮已经触碰业务工具；已停止自动重放，请先核对业务系统状态。",
    GATEWAY_START_RECOVERY_EVIDENCE_UNAVAILABLE:
      "智能体启动异常，且无法确认是否已调用业务工具；已停止自动重放。",
    GATEWAY_TIMEOUT:
      "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u7ee7\u7eed\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002",
    PAIRING_REQUIRED: "AgentBridge 服务器尚未获准连接 OpenClaw。",
    AUTHENTICATION_REQUIRED: "网页会话已失效，请重新登录。",
    INVALID_REQUEST: "请求未能提交，请检查图片格式、大小和文字长度。",
    WORKSPACE_INTERNAL_ERROR: "请求提交异常，请刷新查看请求状态；系统不会自动重新发送。",
    WORKSPACE_STREAM_FAILED: "结果连接中断，请刷新查看请求状态；系统不会自动重新发送。",
    WORKSPACE_STREAM_INCOMPLETE: "未收到完整处理结果，请刷新查看请求状态；系统不会自动重新发送。",
  };
  return labels[error.code] || error.message || "操作没有完成。";
}

function toast(message, isError = false, key = message) {
  if (!message) return;
  const normalizedKey = String(key || message);
  let item = state.toasts.get(normalizedKey);
  if (!item?.isConnected) {
    item = document.createElement("div");
    state.toasts.set(normalizedKey, item);
    $("#toast-region").append(item);
  }
  item.className = `toast${isError ? " error" : ""}`;
  item.textContent = message;
  lifecycle.clearTimer(item.dismissTimer);
  while ($("#toast-region").childElementCount > 2) {
    const oldest = $("#toast-region").firstElementChild;
    state.toasts.forEach((value, toastKey) => {
      if (value === oldest) state.toasts.delete(toastKey);
    });
    oldest?.remove();
  }
  item.dismissTimer = sessionScope.timeout(() => {
    item.remove();
    state.toasts.delete(normalizedKey);
  }, 5200);
}

function emptyState(text) {
  const item = document.createElement("div");
  item.className = "empty-state";
  item.textContent = text;
  return item;
}

async function reissueArtifact(taskId, artifactId, button) {
  const detailRequest = state.selectedTaskId === taskId ? ++state.taskDetailRequest : null;
  const scope = sessionScope;
  const api = scopedApi(scope);
  if (!taskId || !artifactId || button.disabled) return;
  const originalLabel = button.textContent;
  button.disabled = true;
  button.textContent = "正在重新获取";
  try {
    const ticket = projectionOrder.begin();
    const result = await api(
      `/api/tasks/${encodeURIComponent(taskId)}/artifacts/` +
        `${encodeURIComponent(artifactId)}/reissue`,
      { method: "POST", body: {}, csrf: true },
    );
    scope.assertCurrent();
    const fresh = projectionOrder.accept(taskId, ticket);
    if (fresh) upsertTaskCard(result);
    scope.assertCurrent();
    if (fresh && state.selectedTaskId === taskId && detailRequest === state.taskDetailRequest) renderTaskDetail(result);
    if (!fresh) scheduleTaskSync(taskId, "task.artifact.refreshed");
    const artifact = result.artifacts?.find(item => item.artifact_id === artifactId);
    toast(
      artifact?.state === "ready" && artifact.download_url && artifact.expires_at
        ? `下载入口已更新，有效至 ${formatTime(artifact.expires_at)}。`
        : "文件状态已更新，请查看卡片中的下载与保留期限。",
      false,
      `artifact:${artifactId}:reissued`,
    );
  } catch (error) {
    if (isCancellation(error)) return;
    toast(
      friendlyError(error),
      true,
      `artifact:${artifactId}:${error.code || "reissue"}`,
    );
  } finally {
    if (button.isConnected) {
      button.disabled = false;
      button.textContent = originalLabel;
    }
  }
}

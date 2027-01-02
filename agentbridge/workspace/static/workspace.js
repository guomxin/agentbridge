import { historyPresentation } from "./workspace_history.mjs";
import { createHistoryAutoload } from "./workspace_history_autoload.mjs";
import { createLifecycle, isCancellation } from "./workspace_lifecycle.mjs";
import { createWorkspaceRequests, sendClientDiagnostic } from "./workspace_request.mjs";
import { createResultView } from "./workspace_results.mjs";
import { createTaskCards } from "./workspace_cards.mjs";
import { createChatProgress } from "./workspace_progress.mjs";
import { createChatStream } from "./workspace_stream.mjs";
import { bindComposerKeyboard, createComposer } from "./workspace_forms.mjs";
import { createConversations, conversationSelection, publicCommand } from "./workspace_conversations.mjs";
import { createPersonalMethods } from "./workspace_personal_methods.mjs";
import { createSkillPicker, createSkillLibrary } from "./workspace_skill_choice.mjs";
import { createSkillForms, profileLabel } from "./workspace_skills.mjs";
import { renderSkillTrialStatus } from "./workspace_skill_trial.mjs";
import { markWorkspaceTiming, clearWorkspaceTimings, configureClientDiagnostics, reportClientDiagnostic } from "./workspace_performance.mjs";
import { createProjectionQueue, createProjectionOrder, enqueueActionableSources } from "./workspace_projection.mjs";
import { createWorkspaceViewState, createReadingScroll, createPreparationHandoff } from "./workspace_navigation.mjs";
import { createNotifications } from "./workspace_notifications.mjs";
import { createToday } from "./workspace_today.mjs";
import { createTaskSearch } from "./workspace_task_search.mjs";
import { createBusinessWatches } from "./workspace_watches.mjs";
import { createDailyDigestSettings } from "./workspace_daily_digest.mjs";
import { createFeedback } from "./workspace_feedback.mjs";
import { createAuth } from "./workspace_auth.mjs";
import { createObservers } from "./workspace_observers.mjs";
import { createTaskActions } from "./workspace_task_actions.mjs";
import { createLegacyTimeline } from "./workspace_legacy_timeline.mjs";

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

let historyAutoload = null;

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

const feedback = createFeedback({ document, $, state, lifecycle, getScope: () => sessionScope });
const { setBusy, showAuthError, friendlyError, toast, preserveToasts, clearToasts, emptyState } = feedback;

let legacyTimeline;
let taskActions;
let observers;
let auth;

const viewState = createWorkspaceViewState({
  storage: viewStorage,
  getAccountId: () => state.account?.accountId,
  getHostId: () => state.conversation?.activeId
    ? "shared:" + state.conversation.activeId + ":" +
      (state.conversation.conversations?.find(c => c.id === state.conversation.activeId)?.epoch ?? state.conversation.epoch ?? 0)
    : state.hostChoices?.default_instance_id || null,
});
const preparationHandoff = createPreparationHandoff({
  getScope: () => sessionScope,
  read: (taskId, scope) => scopedApi(scope)(`/api/tasks/${encodeURIComponent(taskId)}`),
  navigate: url => { if (readingScroll) viewState.saveReading(readingScroll.snapshot()); window.location.assign(url); },
  openResult: async taskId => { if (await switchView("tasks") !== false) await loadTaskDetail(taskId); },
});
const { api, fetchChatStreamResponse } = createWorkspaceRequests({
  document, getScope: () => sessionScope, getPage: () => state.webPage, getViewInstance: () => state.hostChoices?.default_instance_id,
  addLiveProgress: (...args) => addLiveProgress(...args),
});
configureClientDiagnostics((payload) => {
  if (!state.account) return;
  return sendClientDiagnostic(payload, { document });
});
const conversations = createConversations({
  document, $, state, api, getScope: () => sessionScope,
  messageElement: (...args) => legacyTimeline.messageElement(...args),
  scrollChat: (...args) => legacyTimeline.scrollChat(...args),
  toast,
  saveReading: () => { if (readingScroll) viewState.saveReading(readingScroll.snapshot()); },
  restoreReading: () => {
    const saved = viewState.reading();
    if (saved && readingScroll) readingScroll.restore(saved);
    else legacyTimeline.scrollChat(true);
  },
  switchView,
  loadTaskDetail: (...args) => taskActions.loadTaskDetail(...args),
  executeChatMessage,
  resetComposer: () => { clearComposerAttachments(); skillPicker.clear(); },
  syncSkillSources: () => syncSkillSources(),
  appendSkillFeedback: (...args) => appendSkillFeedback(...args),
  resetChat: () => {
    // Stop reading the old reply without canceling the accepted server job.
    state.chatScope?.dispose();
    state.chatScope = sessionScope.child();
    lifecycle.clearTimer(state.chatTimer);
    setBusy($("#chat-form"), false);
    closeImageViewer();
  },
  alignHost: () => { if (state.hostChoices) showHostChoices(state.hostChoices); },
  syncComposer: () => renderComposerTrial(),
  restoreComposer: choice => { renderComposerAttachments(); if (choice) void skillPicker.expand(choice); },
  refreshPicker: () => skillPicker.refresh(),
  reload: switching => switching ? enterWorkspace(state.account) : reloadHostWorkspace(),
});
const { renderMarkdown, groupQueryCards, restoreHistoryCardState, resetHistoryGroups, renderTaskPlan, appendArtifactList } =
  createResultView({
    document, state,
    reissueArtifact: (...args) => taskActions.reissueArtifact(...args),
    openTask: async taskId => { if (await switchView("tasks") !== false) await loadTaskDetail(taskId); },
    timers: { setTimeout: (fn, ms) => sessionScope.timeout(fn, ms), clearTimeout: id => lifecycle.clearTimer(id) },
  });
const { ensureLiveMessage, adoptLiveMessage, handleChatProgress, addLiveProgress,
  handleChatDelta, restoreActiveDispatches } = createChatProgress({
  document, state, $,
  scrollChat: (...args) => legacyTimeline.scrollChat(...args),
  scheduleChatRefresh,
  renderMarkdown,
  attachDispatchCancel: (...args) => legacyTimeline.attachDispatchCancel(...args),
});
const { consumeChatStream } = createChatStream({
  state, getScope: () => state.chatScope || sessionScope, fetchChatStreamResponse, adoptLiveMessage,
  addLiveProgress, ensureLiveMessage, handleChatProgress, handleChatDelta,
  attachDispatchCancel: (...args) => legacyTimeline.attachDispatchCancel(...args),
  agentFailureMessage: (...args) => legacyTimeline.agentFailureMessage(...args),
  renderRunFailure: (...args) => legacyTimeline.renderRunFailure(...args),
});
const { upsertTaskCard, renderTasks, renderTaskDetail, renderSkillCard, appendSkillFeedback, resetTaskCardControllers, retireTaskCardControllers } = createTaskCards({
  document, state, $,
  renderChatTimeline: (...args) => legacyTimeline.renderChatTimeline(...args),
  scrollChat: (...args) => legacyTimeline.scrollChat(...args),
  setTimelineNode: (...args) => legacyTimeline.setTimelineNode(...args),
  loadTaskDetail: (...args) => taskActions.loadTaskDetail(...args),
  switchView,
  continueTask: (...args) => taskActions.continueTask(...args),
  emptyState, appendArtifactList, renderTaskPlan,
  submitTaskFeedback: (...args) => taskActions.submitTaskFeedback(...args),
  submitSkillFeedback: (...args) => taskActions.submitSkillFeedback(...args),
  prepareTargets: (...args) => taskActions.prepareTargets(...args),
  refreshQuery: (...args) => taskActions.queryOaPending(...args),
  getViewScope: () => viewScope,
  compareWorkLog: (taskId, revision, scope) => scopedApi(scope)(
    `/api/tasks/${encodeURIComponent(taskId)}/work-log/compare`,
    { method: "POST", body: { revision }, csrf: true, timeoutMs: 45000 },
  ),
  probeRecovery: (...args) => taskActions.probeOaPendingRecovery(...args),
  prepareRecovery: (...args) => taskActions.prepareOaPendingRecovery(...args),
  getScope: () => sessionScope,
  restartOaLogin: async instance => {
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
      undefined, undefined, context && { ...context, detached: true });
  },
  openPreparation: (taskId, options) => preparationHandoff.start(taskId, options),
  viewState,
  queryRemaining: (...args) => taskActions.queryOaBatchRemaining(...args),
  onWatch: target => openBusinessWatch(target),
  loadHistoryPage: (taskId, cursor) => scopedApi(sessionScope)(
    `/api/tasks/${encodeURIComponent(taskId)}/oa-history/next`,
    { method: "POST", body: { cursor }, csrf: true, timeoutMs: 45000 },
  ),
});
const taskSearch = createTaskSearch({
  state, $, getScope: () => sessionScope,
  request: (path, scope) => scopedApi(scope)(path, { timeoutMs: 15000 }),
  renderTasks, viewState,
  onApply: () => {
    viewScope.replace("task-detail").dispose();
    state.taskDetailRequest++; state.selectedTaskId = null;
    const detail = $("#task-detail");
    detail.replaceChildren(emptyState("选择一个任务查看进展"));
    detail.classList.add("mobile-empty"); delete detail.dataset.taskId;
  },
});
const businessWatches = createBusinessWatches({
  document, $, getScope: () => viewScope,
  request: (path, scope, options) => scopedApi(scope)(path, options),
});
const dailyDigestSettings = createDailyDigestSettings({
  document, $, getScope: () => viewScope,
  request: (path, scope, options) => scopedApi(scope)(path, options),
});
const todayPanel = createToday({
  document, $, getScope: () => viewScope, selection: () => state.hostChoices,
  request: (path, scope, options) => scopedApi(scope)(path, options),
  queryPending: (...args) => taskActions.queryOaPending(...args),
  openTask: taskId => loadTaskDetail(taskId),
  openWatch: async id => {
    const current = viewScope;
    await selectTaskPanel("watches");
    if (current.current() && state.taskPanel === "watches") await businessWatches.select(id);
  },
});
const inbox = createNotifications({
  document, $, toast,
  request: async (path, scope, options) => {
    const data = await scopedApi(scope)(path, options);
    if (data.accountId !== state.account?.accountId) throw new Error("Workspace account changed");
    return data;
  },
  queryDigest: async (item, number) => {
    const scope = sessionScope, view = state.conversation;
    if (!view?.capabilities?.unified || view.access !== "active" || !view.activeId || state.hostBlocked || state.conversationBlocked ||
        state.activeStreams.size || state.composerSkillTrial || state.hostChanging ||
        !/^[0-9a-f]{64}$/.test(item.id) || !Number.isSafeInteger(number) || number < 1)
      return toast("请先选择可用会话，再核对简报原项。", true);
    if (await switchView("chat") === false || !scope.current() || state.conversation?.revision !== view.revision ||
        state.conversation?.activeId !== view.activeId) return false;
    const context = view.context && { ...view.context, detached: true };
    await executeChatMessage("查询我的 OA 待办", undefined, [], undefined, undefined, undefined,
      undefined, undefined, context, { event: item.id, number });
    return true;
  },
  navigate: async item => {
    if (item.kind === "system") {
      const current = sessionScope;
      if (await switchView("chat") === false || !current.current()) return false;
      const input = $("#chat-form textarea[name='message']");
      const label = item.system === "oa" ? "OA" : "泰华";
      const cmd = item.system === "oa" ? "登录 OA" : "检查泰华登录状态";
      if (input && !input.value.trim()) input.value = cmd;
      input?.focus({ preventScroll: true });
      toast("已切换到对话页，可发送「" + cmd + "」重新核验" + label + "登录状态。");
      return true;
    }
    const alreadyInTasks = state.activeView === "tasks";
    const current = sessionScope;
    if (await switchView("tasks", undefined, { skipPanel: true }) === false || !current.current()) return false;
    const view = viewScope;
    const target = item.kind === "watch" ? "watches" : "today";
    if (!alreadyInTasks || state.taskPanel !== target)
      await selectTaskPanel(target);
    if (!view.current() || state.taskPanel !== target) return false;
    if (item.kind === "watch") return businessWatches.select(item.watchId);
    if (!todayPanel.ready()) return false;
    const log = item.kind === "log";
    const anchor = $(log ? "#log-reminder-settings" : "#today-title");
    if (log) anchor.open = true;
    anchor.scrollIntoView({ block: "start" });
    return true;
  },
});

async function openToday(intent) {
  const current = sessionScope;
  if (await switchView("tasks", undefined, { skipPanel: true }) === false || !current.current()) return;
  selectTaskPanel("today", { load: false });
  await todayPanel.activate(intent);
  if (intent !== "today" && current.current() && state.taskPanel === "today") $("#compare-title").scrollIntoView({ block: "start" });
}

const skillPicker = createSkillPicker({
  document, $, state, api, getScope: () => sessionScope, toast,
  savePreference: conversations.savePreference,
});
const { handleComposerPaste, handleComposerDragOver, handleComposerDragLeave,
  handleComposerDrop, addComposerFiles, clearComposerAttachments, renderComposerAttachments, beginComposerTrial, clearComposerTrial, renderComposerTrial, sendChat } = createComposer({
  document, state, $, toast, getScope: () => state.chatScope || sessionScope, executeChatMessage,
  queryOaPending: (...args) => taskActions.queryOaPending(...args),
  openToday, skillPicker,
});
const { loadSkillDrafts, syncSkillSources, addSkillFeedback, canLeaveSkillEditor, canAutoReloadSkillEditor } = createSkillForms({
  document, state, $, api, startTrial, getScope: () => viewScope, showManager: () => skillLibrary.showManager(),
});
const personalMethods = createPersonalMethods({ document, $, state, api, profileLabel, getScope: () => viewScope });
const skillLibrary = createSkillLibrary({
  personalMethods,
  document, $, state, api, getScope: () => viewScope, loadSkillDrafts, addSkillFeedback, selectSkill, emptyState,
});
const projectionOrder = createProjectionOrder({ onOverflow: () => scheduleChatRefresh(100, 1) });
const projectionQueue = createProjectionQueue({
  fetchBatch: async ids => {
    const ticket = projectionOrder.begin();
    const result = await scopedApi(sessionScope)(`/api/tasks/projections?ids=${encodeURIComponent(ids.join(","))}`);
    return {
      items: (result.items || []).filter(item => projectionOrder.accept(item.taskId, ticket)),
      unavailableTaskIds: (result.unavailableTaskIds || []).filter(id => projectionOrder.accept(id, ticket)),
    };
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
    if (state.activeView === "tasks" && state.taskPanel === "records" && state.selectedTaskId === detail.task.task_id) loadTaskDetail(detail.task.task_id);
  },
  retire: retireTaskCard,
  render: () => { renderChatTimeline(); scrollChat(); },
  onError: error => { if (!isCancellation(error)) toast(`更新任务失败：${friendlyError(error)}`, true, "task-projections"); },
  onOverflow: () => scheduleChatRefresh(100, 1),
  timers: { setTimeout: (fn, ms) => sessionScope.timeout(fn, ms), clearTimeout: id => lifecycle.clearTimer(id) },
});

legacyTimeline = createLegacyTimeline({
  document, $, state, api,
  getScope: () => sessionScope,
  scopedApi, conversations, projectionOrder,
  renderMarkdown, groupQueryCards, restoreHistoryCardState, resetHistoryGroups,
  ensureLiveMessage, addLiveProgress, handleChatDelta, restoreActiveDispatches,
  upsertTaskCard, retireTaskCard, renderSkillCard, scheduleTaskSync,
  switchView,
  loadTaskDetail: (...args) => taskActions.loadTaskDetail(...args),
  executeChatMessage, toast, friendlyError,
  getReadingScroll: () => readingScroll,
  getInitialReading: () => initialReading,
  setInitialReading: value => { initialReading = value; },
  getHistoryAutoload: () => historyAutoload,
});
const {
  loadChat, messageElement, closeImageViewer, setTimelineNode, ingestTimelineEntry,
  renderChatTimeline, loadMoreHistory, renderRunFailure, dismissTerminalLiveMessages,
  hydrateSkillCards, scrollChat, resetHistoryControls,
} = legacyTimeline;

taskActions = createTaskActions({
  document, $, state,
  getScope: () => sessionScope,
  getViewScope: () => viewScope,
  scopedApi, conversations, taskSearch, selectTaskPanel, projectionOrder,
  upsertTaskCard, renderChatTimeline, renderTasks, renderTaskDetail, scheduleTaskSync,
  switchView, executeChatMessage, ingestTimelineEntry, emptyState, toast, friendlyError,
});
const { loadTasks, loadTaskDetail, loadEndpoints } = taskActions;

observers = createObservers({
  document, $, state, lifecycle,
  getScope: () => sessionScope,
  scopedApi, conversations, inbox, todayPanel, dailyDigestSettings,
  projectionQueue, ingestTimelineEntry, hydrateSkillCards, canAutoReloadSkillEditor,
  disposeHistoryAutoload: () => { historyAutoload?.dispose(); historyAutoload = null; },
  clientVersion: CLIENT_VERSION,
});
const {
  loadGatewayStatus, startWorkspaceObservers, stopWorkspaceObservers,
  scheduleWorkspaceRefresh, openTimelineStream,
} = observers;

auth = createAuth({
  $, state, api, lifecycle,
  getScope: () => sessionScope,
  setBusy, showAuthError, friendlyError, enterWorkspace,
});
const { switchAuth, login, startEnrollment, restoreEnrollment, completeEnrollment } = auth;

document.addEventListener("DOMContentLoaded", bootstrap);
window.addEventListener("pagehide", () => {
  conversations.directory?.flushDraft?.();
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
  selectTaskPanel("records", { load: false });
  taskSearch.reset();
  resetHistoryGroups();
  resetTaskCardControllers();
  projectionQueue.reset();
  projectionOrder.reset();
  resetHistoryControls();
  clearWorkspaceTimings();
  for (const name of ["liveMessages", "activeStreams", "historyMessages", "localMessages",
    "syncedMessages", "taskCards", "taskFeedback", "oaPendingRecovery", "batchRemaining", "actionableGroups", "skillCards", "taskCardMeta", "queryGroupOpen", "taskSyncTimers"]) {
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
    "#skill-list", "#skill-authoring", "#telegram-links", "#composer-attachments"]) $(selector).replaceChildren();
  if (keepShared) preserveToasts(sessionScope);
  else clearToasts();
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
  bindComposerKeyboard(composer);
  composer.addEventListener("dragover", handleComposerDragOver);
  composer.addEventListener("dragleave", handleComposerDragLeave);
  composer.addEventListener("drop", handleComposerDrop);
  $("#refresh-chat").addEventListener("click", () => {
    if (state.conversationBlocked) return reloadHostWorkspace();
    conversations.clearSendError();
    if (state.conversation?.capabilities?.unified) {
      void conversations.refresh({refreshDirectory:true});
    } else {
      if (!state.conversation?.activeId) void conversations.refresh();
      loadChat();
    }
    loadGatewayStatus();
  });
  $("#refresh-tasks").addEventListener("click", () => {
    if (state.taskPanel === "today") return todayPanel.refresh();
    if (state.taskPanel !== "watches") return loadTasks();
    businessWatches.refresh();
    dailyDigestSettings.refresh({ review: true });
  });
  for (const [i, [id, panel]] of taskTabs.entries()) {
    $(id).addEventListener("click", () => selectTaskPanel(panel));
    $(id).addEventListener("keydown", event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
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
  return auth.showAuth();
}

function showHostChoices(choices) {
  if (state.hostChoices?.default_instance_id !== choices.default_instance_id) state.hostCapabilities = null;
  if (state.webPage && state.conversation?.activeId) {
    const members = state.conversation.conversations.find(c => c.id === state.conversation.activeId)?.endpointIds || [];
    const web = state.conversation.endpoints.filter(e => e.channel === "web" && members.includes(e.id));
    const match = web.find(e => e.instanceId === state.pageHost) || web.find(e => e.instanceId === choices.default_instance_id) || web[0];
    if (match && choices.items.some(i => i.instance_id === match.instanceId && i.selectable))
      choices = { ...choices, default_instance_id: match.instanceId, default_unavailable: false };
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
    const local = state.webPage && state.conversation?.activeId;
    const unified = local && state.conversation.capabilities?.unified;
    if (local) state.pageHost = target;
    const choices = local ? { ...state.hostChoices, default_instance_id: target, default_unavailable: false } :
      await scopedApi(scope)("/api/hosts/default", {
        method: "POST", csrf: true, timeoutMs: 15000,
        body: { instanceId: target, expectedRevision: state.hostChoices.revision },
      });
    scope.assertCurrent();
    if (state.conversation?.activeId && !state.conversationBlocked && choices?.default_instance_id === target) {
      // Revalidate the same web cursor. Never replace it with another tab's
      // selection or import a private history on an ordinary host switch.
      const verified = await conversations.refresh({ switchingHost: true });
      scope.assertCurrent();
      if (verified && unified) {
        showHostChoices(choices);
        loadGatewayStatus();
      } else if (verified) await reloadHostWorkspace({ sharedChoices: choices });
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
          form.elements.message.focus({ preventScroll: true });
        }
      }
      conversations.sync();
    }
  }
}

async function reloadHostWorkspace({ message, attachments, skillTrial, skillChoice, sharedChoices } = {}) {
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
  state.chatScope = sessionScope.child();
  resetWorkspaceState(keepShared);
  state.account = account;
  taskSearch.restore();
  initialReading = null;
  readingScroll?.dispose();
  readingScroll = createReadingScroll({ container: $("#chat-messages"), notice: $("#chat-new-content"), save: value => viewState.saveReading(value) });
  historyAutoload = createHistoryAutoload({
    container: $("#chat-messages"), scope: accountScope,
    load: loadMoreHistory, pending: () => historyPresentation(state).pending,
    ready: () => state.currentLoaded && !state.historyLoading && !state.historyRestoring,
    active: () => state.activeView === "chat",
  });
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
  state.webPage = state.pageHost = null;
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

async function switchView(view, permit, { skipPanel = false } = {}) {
  if (view === state.activeView && view === "skills") return true;
  const previousScope = viewScope;
  if (!await canLeaveSkillEditor(permit) || !previousScope.current()) return false;
  if (view !== "chat") preparationHandoff.cancel();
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

const taskTabs = [["#task-records-tab", "records"], ["#today-tab", "today"], ["#business-watches-tab", "watches"]];
function activateTaskPanel(panel) {
  if (panel === "today") return todayPanel.activate();
  if (panel === "watches") {
    dailyDigestSettings.activate();
    return businessWatches.activate();
  }
  return loadTasks();
}

function selectTaskPanel(panel, { load = true } = {}) {
  state.taskPanel = panel;
  for (const [id, name] of taskTabs) {
    const selected = panel === name;
    $(id).classList.toggle("active", selected); $(id).setAttribute("aria-selected", String(selected));
    $(id).tabIndex = selected ? 0 : -1;
    $(id.replace("-tab", "-panel")).hidden = !selected;
  }
  if (panel !== "records") {
    viewScope.replace("task-detail").dispose();
    viewScope.replace("work-log-comparison").dispose();
    state.taskDetailRequest++;
  }
  todayPanel.deactivate();
  businessWatches.deactivate();
  dailyDigestSettings.deactivate();
  if (load && state.activeView === "tasks") return activateTaskPanel(panel);
}

async function openBusinessWatch(target) {
  const accountScope = sessionScope.replace("watch-open");
  if (await switchView("tasks") === false || !accountScope.current()) return;
  selectTaskPanel("watches", { load: false });
  dailyDigestSettings.activate();
  await businessWatches.activate();
  if (accountScope.current() && state.activeView === "tasks" && state.taskPanel === "watches")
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
  internalRead = false,
) {
  if (state.conversationBlocked || state.hostChanging || state.conversationSwitching || state.conversation?.activeId &&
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
    markWorkspaceTiming("send_blocked", { status: reason });
    reportClientDiagnostic({ event: "send_blocked", reason });
    toast?.(text, true, "send-blocked");
    return;
  }
  const scope = state.chatScope || sessionScope;
  const api = scopedApi(scope);
  dismissTerminalLiveMessages();
  if (state.conversation?.activeId) {
    sessionScope.replace("conversation-read").dispose();
    conversations.clearSendError();
    state.localMessages.clear();
  }
  const original = state.conversation;
  const idempotencyKey = crypto.randomUUID();
  markWorkspaceTiming("send", { requestId: idempotencyKey });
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
  scrollChat({ force: true });
  setBusy(form, true);
  const live = ensureLiveMessage(idempotencyKey);
  live.requestMessage = message;
  live.requestSkillTrial = skillTrial ? { ...skillTrial } : undefined;
  renderSkillTrialStatus(document, live, skillTrial, true);
  addLiveProgress(idempotencyKey, "正在连接智能体", "active");
  try {
    const choices = state.hostChoices;
    if (state.hostCapabilities && ((!state.conversation?.activeId && attachments.length && !state.hostCapabilities.includes("attachments"))
        || (skillTrial && !state.hostCapabilities.includes("skill_trial")))) {
      throw new Error("当前宿主尚未开放该输入，请选择支持图片或技能试用的宿主。");
    }
    if (!continuationTaskId && (!choices?.default_instance_id || choices.default_unavailable)) throw new Error("请先选择可用的默认宿主。");
    const hostSelection = continuationTaskId ? { continuationTaskId }
      : { instanceId: choices.default_instance_id, expectedRevision: choices.revision };
    if (!skillTrial && !continuationTaskId) {
      const limits = contextOverride?.confirmedItem ? (internalRead ? {noSend:true} : {noFetch:true, noSend:true})
        : original?.activeId && !contextOverride ? conversations.turn.limits() : {};
      const context = await conversations.turn.prepare(contextOverride);
      scope.assertCurrent();
      if (original?.capabilities?.unified && (original.revision !== state.conversation?.revision ||
          original.activeId !== state.conversation?.activeId || original.epoch !== state.conversation?.epoch))
        throw Object.assign(Error("会话已变更"), { code: "CONVERSATION_CHANGED" });
      Object.assign(hostSelection, conversationSelection(original, context));
      if (Object.keys(limits).length) hostSelection.conversation.turnLimits = limits;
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
        const account = sessionScope;
        const refreshed = await conversations.refresh();
        if (!refreshed && scope.current()) await enterWorkspace(state.account);
        // Adopting the first real thread disposed the sending scope. Restore
        // keyboard focus only if the user hasn't moved to another control.
        if (refreshed && account.current() && state.activeView === "chat" &&
            document.activeElement === document.body && !form.inert) {
          form.elements.message.focus({ preventScroll: true });
        }
        return;
      }
      if (!contextOverride) {
        await conversations.turn.sent(idempotencyKey);
        scope.assertCurrent();
        conversations.directory?.clearDraft?.(original);
      }
      state.localMessages.delete(idempotencyKey);
      lifecycle.clearTimer(state.chatTimer);
      await conversations.refresh();
    } else scheduleChatRefresh(500, 1);
  } catch (error) {
    if (!scope.current() || (isCancellation(error) && !state.conversation?.activeId)) return;
    if (!skillTrial && !continuationTaskId && state.webPage && state.conversation?.create) {
      const receipt = await api("/api/conversations", {
        method: "POST", csrf: true,
        body: { desktop: 1, action: "birthReceipt", requestKey: idempotencyKey },
      }).catch(() => null);
      if (!scope.current()) return;
      if (receipt?.id) {
        conversations.directory.created();
        if (!await conversations.refresh() && scope.current()) await enterWorkspace(state.account);
        if (receipt.state === "stopped") toast("会话已建立，首轮已停止。请核对后再发送。", true);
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
      if (await reloadHostWorkspace(contextOverride ? {} : { message, attachments, skillTrial, skillChoice })) {
        const reason = error.code === "CONVERSATION_CHANGED"
          ? "会话已更新，草稿未发送。请核对会话后再发送。" : friendlyError(error);
        toast(reason, true, "host-default");
      }
      return;
    }
    if (state.conversation?.activeId) {
      conversations.failSend(idempotencyKey, contextOverride ? "" : message, error, friendlyError(error),
        contextOverride?.confirmedItem);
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
  state.taskListTimer = sessionScope.timeout(() => loadTasks({ automatic: true }), 260);
  if (["task.operation.failed", "task.operation.outcome_unknown"].includes(eventType)) {
    toast(eventType === "task.operation.outcome_unknown" ? "一项业务操作的最终结果需要核对。" : "一项业务操作执行失败。",
      true, `task:${taskId}:failure`);
  }
}

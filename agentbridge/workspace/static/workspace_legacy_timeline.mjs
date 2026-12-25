import { historyPresentation, loadHistoryPage, applyHistoryPage, appendMessageImages, timelineEntryMedia } from "./workspace_history.mjs";
import { restoreHistoryAnchor } from "./workspace_history_autoload.mjs";
import { isCancellation as defaultIsCancellation } from "./workspace_lifecycle.mjs";
import { formatTime, parseTimestampMilliseconds, textHash, historyMessageKey } from "./workspace_results.mjs";
import { profileLabel } from "./workspace_skills.mjs";
import { renderSkillTrialStatus as defaultRenderSkillTrialStatus } from "./workspace_skill_trial.mjs";
import { reconcileChildren } from "./workspace_dom.mjs";
import { replyHostLabel } from "./workspace_hosts.mjs";
import { markWorkspaceTiming as defaultMarkWorkspaceTiming } from "./workspace_performance.mjs";
import { applyCurrentSnapshot } from "./workspace_projection.mjs";
import { timelineNodeMatchesKey } from "./workspace_navigation.mjs";

export function createLegacyTimeline({
  document,
  $,
  state,
  api,
  getScope,
  scopedApi,
  conversations,
  projectionOrder,
  renderMarkdown,
  groupQueryCards,
  restoreHistoryCardState,
  resetHistoryGroups,
  ensureLiveMessage,
  addLiveProgress,
  handleChatDelta,
  restoreActiveDispatches,
  upsertTaskCard,
  retireTaskCard,
  renderSkillCard,
  scheduleTaskSync,
  switchView,
  loadTaskDetail,
  executeChatMessage,
  toast,
  friendlyError,
  getReadingScroll = () => null,
  getInitialReading = () => null,
  setInitialReading = () => {},
  getHistoryAutoload = () => null,
  markWorkspaceTiming = defaultMarkWorkspaceTiming,
  renderSkillTrialStatus = defaultRenderSkillTrialStatus,
  isCancellation = defaultIsCancellation,
  customRenderChatTimeline = null,
  customMessageElement = null,
  customIngestTimelineEntry = null,
  customLoadOlderChatMessages = null,
  customLoadTaskHistory = null,
  customHydrateSkillCards = null,
  customAddVisibleSkillCards = null,
  customRenderRunFailure = null,
}) {
  let historyControls = null;

  const callRenderTimeline = () => customRenderChatTimeline ? customRenderChatTimeline() : renderChatTimeline();
  const callMessageElement = (msg) => customMessageElement ? customMessageElement(msg) : messageElement(msg);
  const callIngestEntry = (entry, render, advance) =>
    customIngestTimelineEntry ? customIngestTimelineEntry(entry, render, advance) : ingestTimelineEntry(entry, render, advance);
  const callHydrateSkills = () => customHydrateSkillCards ? customHydrateSkillCards() : hydrateSkillCards();
  const callAddVisibleSkills = () => customAddVisibleSkillCards ? customAddVisibleSkillCards() : addVisibleSkillCards();
  const callRenderRunFailure = (...args) => customRenderRunFailure ? customRenderRunFailure(...args) : renderRunFailure(...args);

  function resetHistoryControls() {
    historyControls = null;
  }

  function scrollChat(options) {
    getReadingScroll()?.update(options);
  }

  async function loadChat() {
    if (state.conversationBlocked) return;
    if (state.conversation?.activeId || state.conversation?.capabilities?.unified) {
      if (state.sharedHistoryLoaded) return conversations.refresh();
      state.sharedHistoryLoaded = true;
      conversations.render();
      getReadingScroll()?.restore(getInitialReading());
      setInitialReading(null);
      markWorkspaceTiming("chat_loaded");
      return;
    }
    if (state.historyRestoring) return;
    const scope = getScope().replace("chat-load");
    const api = scopedApi(scope);
    const container = $("#chat-messages");
    try {
      const ticket = projectionOrder.begin();
      const snapshot = await api("/api/current?active_limit=20&recent_limit=8&message_limit=80&history_limit=32");
      scope.assertCurrent();
      const initial = applyCurrentSnapshot(state, snapshot, {
        ingest: callIngestEntry,
        upsert: (detail, options) => { if (projectionOrder.accept(detail?.task?.task_id, ticket)) upsertTaskCard(detail, options); },
        retire: id => { if (projectionOrder.accept(id, ticket)) retireTaskCard(id); },
      });
      dismissTerminalLiveMessages();
      restoreActiveDispatches(snapshot.dispatches?.items || []);
      callRenderTimeline();
      const skillRead = state.unifiedHistory ? callHydrateSkills() : null;
      if (initial) {
        const reading = getInitialReading(); setInitialReading(null);
        if (reading?.anchor && !reading.atBottom) {
          state.historyRestoring = true;
          callRenderTimeline();
          try {
            let missingSkillNotice = "";
            if (reading.anchor.startsWith("skill:")) {
              const events = await (skillRead || callHydrateSkills());
              if (!events?.some(event => `skill:${event.event_id}` === reading.anchor)) {
                missingSkillNotice = events ? "近期助手记录中没有上次阅读的卡片，已显示当前对话。"
                  : "助手使用记录暂时无法加载，已显示当前对话，稍后会自动重试。";
              }
            }
            scope.assertCurrent();
            const restored = await restoreHistoryAnchor({
              reading, scope,
              hasAnchor: key => [...container.children].some(node => timelineNodeMatchesKey(node, key)),
              pending: () => !missingSkillNotice && historyPresentation(state).pending,
              load: loadMoreHistory,
              progress: () => JSON.stringify([state.historyCursor, state.historyHasMore, state.legacyHistoryLoaded]),
            });
            scope.assertCurrent();
            if (restored.status === "exhausted" && missingSkillNotice) toast(missingSkillNotice, false, "skill-reading-anchor");
            else if (restored.status === "limit") state.historyError = "已恢复部分历史，可继续向上翻阅加载更早内容。";
            else if (["exhausted", "stalled"].includes(restored.status)) state.historyError = "原阅读位置已无法精确恢复，已显示当前可读取的历史内容。";
          } finally {
            if (scope.current()) { state.historyRestoring = false; callRenderTimeline(); }
          }
        }
        scope.assertCurrent();
        getReadingScroll()?.restore(reading);
        if (!state.historyHasMore && !state.legacyHistoryLoaded && state.unifiedHistory) await loadMoreHistory();
      }
      markWorkspaceTiming("chat_loaded");
    } catch (error) {
      if (isCancellation(error)) return;
      if (container.childElementCount === 0) {
        container.replaceChildren(callMessageElement({ role: "system", text: `工作区暂时不可用：${friendlyError(error)}` }));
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
    appendMessageImages({
      document, container: item, images: message.images, formatTime,
      onOpen: openImageViewer, scope: getScope(),
    });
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
        else getScope().timeout(expireViewer, Math.min(2147483647, Math.max(1, expires - Date.now() + 1)));
      };
      getScope().timeout(expireViewer, Math.min(2147483647, Math.max(1, expires - Date.now() + 1)));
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
    markWorkspaceTiming("timeline_received", { taskId: entry?.task_id });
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
        item = callMessageElement({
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
        callRenderTimeline();
        scrollChat();
      }
      return;
    }
    if (entry?.entry_type === "task_event") {
      const taskId = entry.task_id || entry.payload?.taskId;
      const eventType = entry.payload?.eventType;
      if (eventType === "task.business.progress") markWorkspaceTiming("phase_received", {
        taskId, operationId: entry.payload.operationId, requestId: entry.payload.requestId, phase: entry.payload.phase,
      });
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
      const welcome = callMessageElement({ role: "system", text: "开始一个新的工作会话" });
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
        const autoload = getHistoryAutoload();
        if (autoload) void autoload.load();
        else void loadMoreHistory();
      });
      const notice = document.createElement("p"); notice.className = "history-range-notice";
      notice.setAttribute("role", "status"); wrapper.append(button, notice);
      historyControls = { wrapper, button, notice };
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
    const scope = getScope();
    let reading = getReadingScroll()?.snapshot();
    if (state.historyLoading) return false;
    if (state.unifiedHistory) {
      state.historyLoading = true; state.historyError = ""; callRenderTimeline();
      try {
        if (state.historyHasMore) {
          const query = new URLSearchParams({ limit: "32" });
          if (state.historyCursor) {
            query.set("before_created_at", state.historyCursor.createdAt);
            query.set("before_kind", state.historyCursor.kind);
            query.set("before_id", state.historyCursor.id);
          }
          const ticket = projectionOrder.begin();
          const page = await scopedApi(scope)(`/api/history?${query}`);
          scope.assertCurrent();
          reading = getReadingScroll()?.snapshot();
          applyHistoryPage(state, page, {
            ingest: callIngestEntry,
            upsert: (detail, options) => { if (projectionOrder.accept(detail.task.task_id, ticket)) upsertTaskCard(detail, options); },
            retire: id => { if (projectionOrder.accept(id, ticket)) retireTaskCard(id); },
          });
          callAddVisibleSkills();
        } else if (!state.legacyHistoryLoaded) {
          await loadLegacyHistory();
          reading = getReadingScroll()?.snapshot();
        }
        scope.assertCurrent();
        return true;
      } catch (error) {
        reading = getReadingScroll()?.snapshot();
        if (!isCancellation(error) && scope.current()) state.historyError = `历史内容暂时无法加载：${friendlyError(error)}。请点击重试。`;
        return false;
      } finally {
        if (scope.current()) {
          state.historyLoading = false; callRenderTimeline();
          if (reading) getReadingScroll()?.restore(reading);
        }
      }
    }
    try {
      await loadHistoryPage({
        state, getScope,
        loadMessages: customLoadOlderChatMessages || loadOlderChatMessages,
        loadTasks: customLoadTaskHistory || loadTaskHistory,
        loadLegacy: loadLegacyHistory,
        render: callRenderTimeline,
      });
    } catch (error) {
      if (!isCancellation(error)) toast(`加载历史内容失败：${friendlyError(error)}`, true);
      return false;
    } finally {
      if (scope.current() && reading) getReadingScroll()?.restore(reading);
    }
    return true;
  }

  async function loadLegacyHistory() {
    if (state.legacyHistoryLoading || state.legacyHistoryLoaded) return;
    const scope = getScope().replace("legacy-history");
    state.legacyHistoryLoading = true; callRenderTimeline();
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
        const item = callMessageElement(message);
        setTimelineNode(item, { key, createdAt: message.timestamp, order: index });
        state.historyMessages.set(key, item);
      }
      state.legacyHistoryLoaded = true;
      if (!state.unifiedHistory) void callHydrateSkills();
    } catch (error) {
      throw error;
    } finally {
      if (scope.current()) {
        const reading = getReadingScroll()?.snapshot();
        state.legacyHistoryLoading = false; callRenderTimeline();
        if (reading) getReadingScroll()?.restore(reading);
      }
    }
  }

  async function loadTaskHistory() {
    if (state.taskHistoryLoading || !state.taskHistoryHasMore) return;
    const scope = getScope().replace("task-history"), request = scopedApi(scope);
    const container = $("#chat-messages"), height = container.scrollHeight, top = container.scrollTop;
    state.taskHistoryLoading = true; callRenderTimeline();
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
        state.taskHistoryLoading = false; callRenderTimeline();
        container.scrollTop = top + container.scrollHeight - height;
      }
    }
  }

  async function loadOlderChatMessages() {
    const scope = getScope();
    const request = scopedApi(scope);
    const before = Number(state.chatTimelineOldestSequence) || 0;
    if (!before || state.chatTimelineLoadingOlder) return;
    const container = $("#chat-messages");
    const previousHeight = container.scrollHeight;
    const previousTop = container.scrollTop;
    state.chatTimelineLoadingOlder = true;
    callRenderTimeline();
    try {
      const result = await request(
        `/api/timeline?entry_type=chat_message&before=${encodeURIComponent(before)}&limit=500`,
      );
      scope.assertCurrent();
      const items = Array.isArray(result.items) ? result.items : [];
      items.forEach((entry) => callIngestEntry(entry, false, false));
      const oldest = Number(result.oldestSequence) || 0;
      if (oldest) state.chatTimelineOldestSequence = oldest;
      state.chatTimelineHasOlder = Boolean(result.hasMore);
    } catch (error) {
      if (isCancellation(error)) return;
      toast(`加载更早消息失败：${friendlyError(error)}`, true);
    } finally {
      if (!scope.current()) return;
      state.chatTimelineLoadingOlder = false;
      callRenderTimeline();
      container.scrollTop = previousTop + container.scrollHeight - previousHeight;
    }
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
        item = callMessageElement({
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
      if (render) callRenderTimeline();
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
          callRenderRunFailure(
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
          handleChatDelta({
            runId, state: "final", text: entry.text, skillTrial: entry.payload?.skillTrial,
            hostType: entry.source?.hostType, instanceId: entry.source?.host?.instance_id,
          });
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
      item = callMessageElement({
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
      renderSkillTrialStatus(document, { item }, entry.payload?.skillTrial);
    }
    setTimelineNode(item, {
      key: `timeline:${entry.entry_id}`,
      createdAt: entry.created_at,
      order: Number(entry.sequence) || 0,
    });
    if (render) callRenderTimeline();
  }

  function timelineEntryImages(entry) {
    return timelineEntryMedia(entry);
  }

  function removeMatchingHistoryMessage(entry) {
    if (!state.historyMessages) return;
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
      if (await switchView("tasks") !== false) await loadTaskDetail(taskId, { fromWaiting: true });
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
          const labels = { stopped: "已停止生成回复", completed: "回复已完成", unknown: "原运行状态待核对" };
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
    state.liveMessages?.forEach((live, runId) => {
      if (!live?.item?.classList.contains("failed")) return;
      live.item.remove();
      state.liveMessages.delete(runId);
    });
  }

  function agentFailureMessage(value, safeToRetry, runState) {
    const text = String(value || "").trim();
    if (runState === "aborted" && text) return text;
    if (runState === "aborted" && safeToRetry) {
      return "智能体处理已停止，尚未调用业务工具，可以安全地重新发送。";
    }
    if (runState === "aborted") {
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
    const scope = getScope();
    const account = state.account;
    if (!account || !state.currentLoaded) return;
    const read = scopedApi(scope)("/api/skills/history").then(result => {
      if (!scope.current() || state.account !== account || !Array.isArray(result.items)) return;
      state.recentSkillEvents = result.items;
      if (callAddVisibleSkills()) {
        const reading = getReadingScroll()?.snapshot();
        callRenderTimeline();
        if (reading) getReadingScroll()?.restore(reading);
      }
      return state.recentSkillEvents;
    }).catch(() => { /* Keep the last known events and retry on the next reconciliation. */ });
    state.skillHistoryRead = read;
    try { return await read; }
    finally { if (state.skillHistoryRead === read) state.skillHistoryRead = null; }
  }

  return {
    loadChat,
    messageElement,
    openImageViewer,
    closeImageViewer,
    setTimelineNode,
    ingestTimelineEntry,
    renderChatTimeline,
    olderChatControl,
    loadMoreHistory,
    loadLegacyHistory,
    loadTaskHistory,
    loadOlderChatMessages,
    reconcileOriginChatMessage,
    timelineEntryImages,
    removeMatchingHistoryMessage,
    appendWaitingTaskButton,
    renderWorkLogRecovery,
    renderRunFailure,
    attachDispatchCancel,
    dismissTerminalLiveMessages,
    agentFailureMessage,
    addVisibleSkillCards,
    hydrateSkillCards,
    scrollChat,
    resetHistoryControls,
  };
}

import { workspaceViewPath } from "./workspace_request.mjs";

const GATEWAY_STATUS_ONLINE_POLL_MS = 30000;
const GATEWAY_STATUS_OFFLINE_POLL_MS = 5000;

export function createObservers({
  document,
  $,
  state,
  lifecycle,
  getScope,
  scopedApi,
  conversations,
  inbox,
  todayPanel,
  dailyDigestSettings,
  projectionQueue,
  ingestTimelineEntry,
  hydrateSkillCards,
  canAutoReloadSkillEditor,
  disposeHistoryAutoload,
  clientVersion = "",
  location = globalThis.location,
}) {
  let workspaceRefreshTimer = null;
  let subscription = null;

  // Multiple visible windows share the origin's HTTP connections. Reserve
  // room for page registration and active turns. Other readers keep polling.
  function subscribe(open) {
    const scope = getScope().replace("idle-subscription");
    subscription = scope;
    scope.defer(() => {
      if (subscription === scope) subscription = null;
    });
    const locks = document.defaultView?.navigator?.locks;
    if (!locks) return open(scope);
    async function acquire() {
      for (let slot = 0; slot < 2 && scope.current(); slot++) {
        const acquired = await locks.request("agentbridge-workspace-reader-" + slot, {ifAvailable:true}, lock => {
          if (!lock) return false;
          if (!scope.current() || document.visibilityState === "hidden" ||
              !state.account || state.conversationBlocked) return true;
          open(scope);
          return new Promise(resolve => scope.defer(() => resolve(true)));
        });
        if (acquired) return;
      }
    }
    // Locks can be unavailable in a restricted browser context. A failed
    // subscription never prevents the periodic reader from running.
    acquire().catch(() => scope.dispose());
  }

  async function loadGatewayStatus() {
    const scope = getScope();
    const api = scopedApi(scope);
    if (
      !state.account ||
      document.visibilityState === "hidden" ||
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
      const [result, credential] = await Promise.all([
        api("/api/gateway").catch(() => ({ available: false, code: "连接状态读取失败" })),
        api("/api/credential-health"),
      ]);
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
      const pending = [...state.taskCards.values()].filter(card => card.dataset.preparationPending === "true");
      for (const card of pending.slice(0, 32)) projectionQueue.enqueue(card.dataset.taskId);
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
      if (state.account && state.gatewayStatusPolling && document.visibilityState !== "hidden") {
        state.gatewayStatusTimer = getScope().timeout(
          loadGatewayStatus,
          available
            ? GATEWAY_STATUS_ONLINE_POLL_MS
            : GATEWAY_STATUS_OFFLINE_POLL_MS,
        );
      }
    }
  }

  function openConversationStream() {
    if (!state.account || state.conversationBlocked || !state.conversation?.capabilities?.unified) return;
    if (document.visibilityState === "hidden") return;
    if (typeof globalThis.EventSource !== "function") return;
    subscribe(connectConversation);
  }

  function connectConversation(scope) {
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
      state.conversationReconnectTimer = getScope().timeout(openConversationStream, delay);
      scope.dispose();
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
    state.timelineReconcileTimer = getScope().interval(() => {
      if (document.visibilityState === "hidden") return;
      if (state.conversationStreamOpen) return;
      reconcileTimeline();
      if (!state.conversationEventSource && !state.eventSource &&
          !state.conversationReconnectTimer && !state.timelineReconnectTimer) {
        if (state.conversation?.capabilities?.unified) openConversationStream();
        else openTimelineStream();
      }
    }, 15000);
    if (state.conversation?.capabilities?.unified) {
      openConversationStream();
      state.conversationPollTimer = getScope().interval(() => {
        if (document.visibilityState === "hidden" || state.conversationStreamOpen) return;
        void conversations.followSelection();
      }, 15000);
    }
    state.clientVersionTimer = getScope().interval(() => {
      if (document.visibilityState !== "hidden") checkClientVersion();
    }, 30000);
    loadGatewayStatus();
  }

  // Idle SSE subscriptions compete with active turns for the browser's
  // per-origin connections. Keep turn streams, cursors and drafts untouched.
  function pauseSubscriptions() {
    subscription?.dispose();
    state.eventSource?.close();
    state.eventSource = null;
    state.conversationEventSource?.close();
    state.conversationEventSource = null;
    state.conversationStreamOpen = false;
    lifecycle.clearTimer(workspaceRefreshTimer);
    workspaceRefreshTimer = null;
    lifecycle.clearTimer(state.conversationReconnectTimer);
    lifecycle.clearTimer(state.timelineReconnectTimer);
    lifecycle.clearTimer(state.gatewayStatusTimer);
    state.conversationReconnectTimer = null;
    state.timelineReconnectTimer = null;
    state.gatewayStatusTimer = null;
  }

  function stopWorkspaceObservers() {
    disposeHistoryAutoload?.();
    pauseSubscriptions();
    lifecycle.clearTimer(state.conversationPollTimer);
    lifecycle.clearTimer(state.timelineReconcileTimer);
    lifecycle.clearTimer(state.clientVersionTimer);
    state.conversationPollTimer = null;
    state.timelineReconcileTimer = null;
    state.clientVersionTimer = null;
    state.gatewayStatusPolling = false;
    state.timelineReconcileActive = false;
    state.clientVersionCheckActive = false;
  }

  function scheduleWorkspaceRefresh() {
    if (document.visibilityState === "hidden") return pauseSubscriptions();
    if (!state.account) return;
    lifecycle.clearTimer(workspaceRefreshTimer);
    workspaceRefreshTimer = getScope().timeout(() => {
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
    if (state.activeView === "tasks" && state.taskPanel === "watches") dailyDigestSettings.refresh();
    if (state.activeView === "tasks" && state.taskPanel === "today") todayPanel.resume();
    if (!state.eventSource) openTimelineStream();
    if (!state.conversationEventSource && state.conversation?.capabilities?.unified) openConversationStream();
  }

  async function reconcileTimeline() {
    if (state.conversationBlocked) return;
    if (state.conversation?.activeId || state.conversation?.capabilities?.unified) return conversations.refresh();
    const scope = getScope();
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
    const scope = getScope();
    const api = scopedApi(scope);
    if (!clientVersion || state.clientVersionCheckActive) return;
    state.clientVersionCheckActive = true;
    try {
      const result = await api("/api/client-version");
      scope.assertCurrent();
      const runActive = state.activeStreams.size > 0;
      const composing = state.hostChanging || state.composerSkillChoice || state.composerAttachments.length || state.hasTurnDraft ||
        $("#chat-form").elements.message.value;
      if (result.version && result.version !== clientVersion && !runActive && !composing && canAutoReloadSkillEditor()) {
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
    if (document.visibilityState === "hidden") return;
    subscribe(connectTimeline);
  }

  function connectTimeline(scope) {
    lifecycle.clearTimer(state.timelineReconnectTimer);
    state.timelineReconnectTimer = null;
    state.eventSource?.close();
    const query = state.currentLoaded || state.timelineCursor
      ? `?after=${encodeURIComponent(state.timelineCursor)}`
      : "";
    const source = new EventSource(workspaceViewPath(`/api/timeline/stream${query}`, state.hostChoices?.default_instance_id));
    scope.defer(() => {
      source.close();
      if (state.eventSource === source) state.eventSource = null;
    });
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
      state.timelineReconnectTimer = getScope().timeout(openTimelineStream, delay);
      scope.dispose();
    };
    source.addEventListener("reconnect", () => reconnect(true));
    source.onerror = () => reconnect(false);
    state.eventSource = source;
  }

  return {
    loadGatewayStatus,
    openConversationStream,
    startWorkspaceObservers,
    stopWorkspaceObservers,
    scheduleWorkspaceRefresh,
    refreshWorkspaceState,
    reconcileTimeline,
    checkClientVersion,
    openTimelineStream,
  };
}

import { isCancellation as defaultIsCancellation } from "./workspace_lifecycle.mjs";
import { formatTime as defaultFormatTime, endpointType } from "./workspace_results.mjs";
import { markWorkspaceTiming as defaultMarkWorkspaceTiming } from "./workspace_performance.mjs";
import { loadTelegramLinks } from "./workspace_telegram.mjs";

export function createTaskActions({
  document,
  $,
  state,
  getScope,
  getViewScope,
  scopedApi,
  conversations,
  taskSearch,
  selectTaskPanel,
  projectionOrder,
  upsertTaskCard,
  renderChatTimeline,
  renderTasks,
  renderTaskDetail,
  scheduleTaskSync,
  switchView,
  executeChatMessage,
  ingestTimelineEntry,
  emptyState,
  toast,
  friendlyError,
  formatTime = defaultFormatTime,
  markWorkspaceTiming = defaultMarkWorkspaceTiming,
  isCancellation = defaultIsCancellation,
  confirm = (message) => globalThis.confirm(message),
}) {
  async function loadTasks(options = {}) {
    await taskSearch.load(options);
  }

  async function loadTaskDetail(taskId, { fromWaiting = false } = {}) {
    if (state.taskPanel !== "records") selectTaskPanel("records", { load: false });
    const scope = getViewScope().replace("task-detail");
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
              ["waiting_user", "active", "running", "outcome_unknown"].includes(result.task?.status)) {
            const binding = { taskId, conversationId: view.activeId, epoch: view.epoch, expectedRevision: view.revision };
            const info = await api("/api/conversations", {
              method: "POST", csrf: true,
              body: { action: "taskSources", ...binding },
            }).catch(() => null);
            if (scope.current() && state.selectedTaskId === taskId && detailRequest === state.taskDetailRequest &&
                info?.source && info.source.cid !== view.activeId && state.conversation?.revision === view.revision)
              renderTaskDetail(result, { ...info.source, binding });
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
    const scope = getScope();
    const result = await scopedApi(scope)(
      `/api/skills/history/${encodeURIComponent(eventId)}/feedback`,
      { method: "POST", body: payload, csrf: true },
    );
    scope.assertCurrent();
    return result;
  }

  async function submitTaskFeedback(taskId, payload) {
    const scope = getScope();
    const result = await scopedApi(scope)(
      `/api/tasks/${encodeURIComponent(taskId)}/feedback`,
      { method: "POST", body: payload, csrf: true },
    );
    scope.assertCurrent();
    return result;
  }

  async function prepareTargets(sourceTaskId, payload) {
    const scope = getScope();
    const ticket = projectionOrder.begin();
    markWorkspaceTiming("selection_sent", { requestId: payload.requestKey });
    const batch = Array.isArray(payload.targetKeys) && payload.targetKeys.length > 1;
    if (batch) markWorkspaceTiming("batch_selection_sent", { requestId: payload.requestKey, taskId: sourceTaskId });
    const result = await scopedApi(scope)(
      `/api/tasks/${encodeURIComponent(sourceTaskId)}/prepare-selection`,
      { method: "POST", body: payload, csrf: true, timeoutMs: 30000 },
    ).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("selection_failed", { requestId: payload.requestKey, taskId: sourceTaskId, status: "failed" });
      throw error;
    });
    scope.assertCurrent();
    if (typeof result?.taskId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId)) {
      throw new Error("办理准备的受理状态尚未确认，请恢复本次准备。");
    }
    markWorkspaceTiming("selection_queued", { requestId: payload.requestKey, runId: result.commandKey, taskId: result.taskId });
    if (batch) markWorkspaceTiming("batch_selection_queued", { requestId: payload.requestKey, taskId: result.taskId });
    if (result.detail) {
      if (projectionOrder.accept(result.detail.task?.task_id, ticket)) upsertTaskCard(result.detail);
    }
    if (result.taskId) scheduleTaskSync(result.taskId, "task.prepare.requested");
    return result;
  }

  async function probeOaPendingRecovery(taskId, payload) {
    const scope = getScope();
    markWorkspaceTiming("recovery_probe_sent", { requestId: payload.requestKey, taskId });
    const result = await scopedApi(scope)(
      `/api/tasks/${encodeURIComponent(taskId)}/oa-pending-recovery/probe`,
      { method: "POST", body: payload, csrf: true, timeoutMs: 30000 },
    ).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("recovery_probe_failed", { requestId: payload.requestKey, taskId, status: "failed" });
      throw error;
    });
    scope.assertCurrent();
    if (result?.canExecute === false && ["verified_complete", "unresolved_still_pending", "blocked"].includes(result.status)) {
      markWorkspaceTiming("recovery_probe_received", { requestId: payload.requestKey, taskId, status: result.status });
    }
    return result;
  }

  async function queryOaBatchRemaining(taskId, payload) {
    const scope = getScope(), ticket = projectionOrder.begin();
    markWorkspaceTiming("quick_query_sent", { requestId: payload.requestKey, taskId });
    try {
      const result = await scopedApi(scope)(
        `/api/tasks/${encodeURIComponent(taskId)}/oa-batch-remaining/query`,
        { method: "POST", body: payload, csrf: true, timeoutMs: 30000 },
      );
      scope.assertCurrent();
      if (typeof result?.taskId !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId)) throw new Error("查询受理状态尚未确认，请恢复同一次查询。");
      markWorkspaceTiming("quick_query_queued", { requestId: payload.requestKey, taskId: result.taskId });
      if (result.detail && projectionOrder.accept(result.detail.task?.task_id, ticket)) upsertTaskCard(result.detail);
      scheduleTaskSync(result.taskId, "task.queued");
      return result;
    } catch (error) {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("quick_query_failed", { requestId: payload.requestKey, taskId, status: "failed" });
      throw error;
    }
  }

  async function prepareOaPendingRecovery(taskId, payload) {
    const scope = getScope();
    markWorkspaceTiming("recovery_prepare_sent", { requestId: payload.requestKey, taskId });
    const result = await scopedApi(scope)(
      `/api/tasks/${encodeURIComponent(taskId)}/oa-pending-recovery/prepare`,
      { method: "POST", body: payload, csrf: true, timeoutMs: 30000 },
    ).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("recovery_prepare_failed", { requestId: payload.requestKey, taskId, status: "failed" });
      throw error;
    });
    scope.assertCurrent();
    if (result?.canExecute === false && result.originalTaskId === taskId
        && ["prepared", "existing", "verified_complete"].includes(result.status)) {
      markWorkspaceTiming("recovery_prepare_received", { requestId: payload.requestKey, taskId: result.taskId, status: result.status });
    }
    if (["prepared", "existing"].includes(result?.status) && typeof result.taskId === "string"
        && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(result.taskId) && result.taskId !== taskId) {
      scheduleTaskSync(result.taskId, "task.prepare.requested");
    }
    return result;
  }

  async function queryOaPending(payload) {
    const scope = getScope();
    const ticket = projectionOrder.begin();
    markWorkspaceTiming("quick_query_sent", { requestId: payload.requestKey });
    const result = await scopedApi(scope)("/api/actions/oa-pending-query", { method: "POST", body: payload, csrf: true, timeoutMs: 30000 }).catch(error => {
      if (scope.current() && !isCancellation(error)) markWorkspaceTiming("quick_query_failed", { requestId: payload.requestKey, status: "failed" });
      throw error;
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
    markWorkspaceTiming("quick_query_queued", { requestId: payload.requestKey, taskId: result.taskId });
    if (result.detail && projectionOrder.accept(result.detail.task?.task_id, ticket)) upsertTaskCard(result.detail);
    if (result.taskId) scheduleTaskSync(result.taskId, "task.prepare.requested");
    return result;
  }

  async function continueTask(task, button, source) {
    if (source) {
      if (button.disabled || state.hostChanging || state.conversationBlocked || state.activeStreams.size) return;
      const scope = getScope(), view = state.conversation, binding = source.binding;
      if (view?.activeId !== binding.conversationId || view.revision !== binding.expectedRevision ||
          view.epoch !== binding.epoch || binding.taskId !== task.task_id || state.selectedTaskId !== task.task_id)
        return toast("会话或事项已变更，请刷新后重新选择。", true);
      button.disabled = true;
      try {
        if (source.kind === "existing") {
          if (await switchView("chat") !== false && scope.current() && state.conversation?.revision === view.revision)
            await conversations.directory.navigate({ id: source.cid, epoch: source.epoch });
          return;
        }
        if (source.kind !== "candidate" || !confirm("将「" + source.title + "」接入「" +
            (view.activeDirectory?.title || "当前会话") + "」？已获准的入口将可查看这一步。接入后仍需" + source.action + "，不会自动提交。")) return;
        const result = await scopedApi(scope)("/api/conversations", {
          method: "POST", csrf: true,
          body: { action: "taskClaim", ...binding, key: source.key },
        });
        if (!result?.saved) throw Error();
        if (await switchView("chat") !== false && scope.current()) await conversations.refresh();
        if (scope.current()) toast(state.conversation?.activeId === binding.conversationId ?
          "已接入原事项，请在卡片中核对。" : "已接入原会话。当前会话已变更，请从事项记录返回。");
      } catch {
        if (scope.current()) toast("未能确认关联结果，请刷新原事项核对。此次关联不会提交业务。", true);
      } finally { button.disabled = false; }
      return;
    }
    if (state.conversation?.capabilities?.unified && !state.conversation.activeId) return;
    if (state.conversation?.activeId) return conversations.continueTask(task.task_id, button);
    const scope = getScope();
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
    const scope = getViewScope().replace("endpoints");
    const api = scopedApi(scope);
    const body = $("#endpoint-list");
    void loadTelegramLinks({
      container: $("#telegram-links"), api, scope, document,
      onError: error => { if (scope.current()) toast(friendlyError(error), true); },
    });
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

  async function reissueArtifact(taskId, artifactId, button) {
    const detailRequest = state.selectedTaskId === taskId ? ++state.taskDetailRequest : null;
    const scope = getScope();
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

  return {
    loadTasks,
    loadTaskDetail,
    submitSkillFeedback,
    submitTaskFeedback,
    prepareTargets,
    probeOaPendingRecovery,
    queryOaBatchRemaining,
    prepareOaPendingRecovery,
    queryOaPending,
    continueTask,
    loadEndpoints,
    reissueArtifact,
  };
}

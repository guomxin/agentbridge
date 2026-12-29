import { cancellationError } from "./workspace_lifecycle.mjs";
import { markWorkspaceTiming, reportClientDiagnostic } from "./workspace_performance.mjs";

export function createChatStream({ state, getScope, fetchChatStreamResponse, adoptLiveMessage, addLiveProgress, ensureLiveMessage, handleChatProgress, handleChatDelta, attachDispatchCancel, agentFailureMessage, renderRunFailure }) {
  async function consumeChatStream({ message, idempotencyKey, attachments = [], skillTrial, skillChoice, hostSelection, onAccepted, onCanceled }) {
    const scope = getScope().child();
    const { controller } = scope.controller();
    const activeStream = {
      controller,
      requestMessage: message,
      requestAttachments: attachments,
      requestSkillTrial: skillTrial ? {...skillTrial} : undefined,
      requestSkillChoice: skillChoice ? {...skillChoice} : undefined,
      runIds: new Set(),
      terminal: false,
      timelineCompleted: false,
      onAccepted,
      onCanceled,
    };
    registerActiveStream(activeStream, idempotencyKey);
    let runId = idempotencyKey;
    const shared = Boolean(hostSelection?.conversation?.id || hostSelection?.conversation?.create);
    let hadToolActivity = false;
    let terminalFailure = null;
    let streamFailure = null;
    let reader = null;
    const closeReader = () => {
      const current = reader;
      reader = null;
      return current ? current.cancel().catch(() => {}) : Promise.resolve();
    };
    const clearProvisionalPreview = () => {
      if (!shared) return;
      for (const id of activeStream.runIds) {
        const live = state.liveMessages?.get(id);
        if (live?.provisional || live?.item?.dataset?.provisional === "true") {
          live.text?.replaceChildren?.();
          live.item?.remove?.();
          state.liveMessages.delete(id);
        }
      }
    };
    scope.defer(closeReader);
    try {
      const response = await fetchChatStreamResponse({
        message,
        idempotencyKey,
        attachments,
        skillTrial: activeStream.requestSkillTrial,
        skillChoice: activeStream.requestSkillChoice,
        hostSelection,
        activeStream,
      });
      scope.assertCurrent();
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        const error = new Error(
          payload?.error?.message || payload?.error?.code || "请求失败",
        );
        error.code = payload?.error?.code;
        error.status = response.status;
        throw error;
      }
      if (!response.body) {
        const error = new Error("浏览器不支持流式响应");
        error.code = "STREAM_UNAVAILABLE";
        throw error;
      }
      activeStream.durable = shared;
      activeStream.creating = Boolean(hostSelection?.conversation?.create);
      reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let stopReading = false;
      readLoop:
      for (;;) {
        const { value, done } = await reader.read();
        scope.assertCurrent();
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
        const blocks = buffer.split("\n\n");
        buffer = done ? "" : blocks.pop() || "";
        for (const block of blocks) {
          const event = parseSseBlock(block);
          if (!event) continue;
          // Shared dispatches use a server-side key while queued. Keep the
          // existing local bubble until accepted hands it over to the host run.
          if (shared && (event.name === "progress" || event.name === "chat")) event.data.runId = runId;
          if (event.name === "accepted" && event.data.runId) {
            markWorkspaceTiming("accepted", {requestId:idempotencyKey, runId:event.data.runId});
            const previousRunId = runId;
            runId = event.data.runId;
            registerActiveStream(activeStream, runId);
            adoptLiveMessage(previousRunId, runId, message);
            ensureLiveMessage(runId, event.data).requestSkillTrial = activeStream.requestSkillTrial;
            addLiveProgress(runId, "请求已交给智能体", "active");
            ensureLiveMessage(runId).actions.replaceChildren();
            if (event.data.canStopGeneration) attachDispatchCancel(runId, event.data.dispatchId, true);
            onAccepted?.();
          } else if (event.name === "progress") {
            if (event.data.kind === "tool" && !hadToolActivity)
              markWorkspaceTiming("first_tool", {requestId:idempotencyKey, runId});
            if (event.data.kind === "tool") hadToolActivity = true;
            handleChatProgress(event.data);
            if (["queued", "waiting_host"].includes(event.data.phase)) {
              attachDispatchCancel(runId, event.data.dispatchId);
            } else if (
              ["dispatching", "reconciling_acceptance"].includes(
                event.data.phase,
              )
            ) {
              ensureLiveMessage(runId).actions.replaceChildren();
            }
          } else if (event.name === "chat") {
            if (event.data.hostType && ["error", "aborted"].includes(event.data.state)) {
              ensureLiveMessage(runId, event.data);
            }
            if (event.data.text && !activeStream.firstTextMarked) {
              activeStream.firstTextMarked = true;
              markWorkspaceTiming("first_text", {requestId:idempotencyKey, runId});
            }
            if (["final", "error", "aborted"].includes(event.data.state)) {
              markWorkspaceTiming("host_terminal", {requestId:idempotencyKey, runId, status:event.data.state});
              activeStream.terminal = true;
              stopReading = true;
            }
            if (["error", "aborted"].includes(event.data.state)) {
              if (event.data.state === "aborted") onCanceled?.();
              terminalFailure = event.data;
            } else {
              if (event.data.state === "final") onAccepted?.();
              handleChatDelta(event.data);
            }
          } else if (event.name === "stream-error") {
            streamFailure = event.data;
            stopReading = true;
          }
          if (stopReading) break readLoop;
        }
        if (done) break;
      }
      if (stopReading && reader) {
        await closeReader();
      }
      if (streamFailure) {
        clearProvisionalPreview();
        const code = streamFailure.code || "GATEWAY_STREAM_FAILED";
        const error = new Error(code);
        error.code = code;
        error.runId = runId;
        error.details = streamFailure.details || {};
        error.safeToRetry = streamFailure.safeToRetry === true;
        throw error;
      }
      if (terminalFailure) {
        clearProvisionalPreview();
        const effectiveToolActivity =
          hadToolActivity || terminalFailure.hadToolActivity === true;
        const safeToRetry =
          typeof terminalFailure.safeToRetry === "boolean"
            ? terminalFailure.safeToRetry
            : terminalFailure.state === "error" && !effectiveToolActivity;
        const text = agentFailureMessage(
          terminalFailure.text,
          safeToRetry,
          terminalFailure.state,
        );
        if (!shared) renderRunFailure(runId, text, safeToRetry, message, attachments, activeStream.requestSkillTrial,
          terminalFailure.skillTrial, onAccepted, onCanceled, terminalFailure.waitingTaskId, activeStream.requestSkillChoice);
        const error = new Error(text);
        error.code =
          terminalFailure.state === "aborted"
            ? "AGENT_RUN_ABORTED"
            : "AGENT_RUN_FAILED";
        error.runId = runId;
        error.details = {hadToolActivity: effectiveToolActivity};
        error.rendered = !shared;
        throw error;
      }
      if (!activeStream.terminal && !activeStream.timelineCompleted) {
        clearProvisionalPreview();
        markWorkspaceTiming("stream_incomplete", {requestId: idempotencyKey, runId});
        reportClientDiagnostic({event: "stream_incomplete", reason: "stream_eof", requestId: idempotencyKey});
        const error = new Error("未收到完整处理结果，请刷新查看请求状态；系统不会自动重新发送。");
        error.code = "WORKSPACE_STREAM_INCOMPLETE";
        error.runId = runId;
        error.safeToRetry = false;
        throw error;
      }
    } catch (error) {
      if (
        activeStream.timelineCompleted &&
        activeStream.controller.signal.aborted
      ) {
        return;
      }
      clearProvisionalPreview();
      if (!scope.current()) throw cancellationError();
      if (shared) error.runId = runId;
      throw error;
    } finally {
      await closeReader();
      unregisterActiveStream(activeStream);
      scope.dispose();
    }
  }

  function registerActiveStream(activeStream, runId) {
    if (!runId) return;
    activeStream.runIds.add(runId);
    state.activeStreams.set(runId, activeStream);
  }

  function unregisterActiveStream(activeStream) {
    activeStream.runIds.forEach((runId) => {
      if (state.activeStreams.get(runId) === activeStream) {
        state.activeStreams.delete(runId);
      }
    });
  }

  function parseSseBlock(block) {
    let name = "message";
    const data = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("event:")) {
        name = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        data.push(line.slice(5).trimStart());
      }
    }
    if (data.length === 0) return null;
    try {
      const value = JSON.parse(data.join("\n"));
      return value && typeof value === "object"
        ? { name, data: value }
        : null;
    } catch {
      return null;
    }
  }

  return { consumeChatStream, registerActiveStream, unregisterActiveStream, parseSseBlock };
}

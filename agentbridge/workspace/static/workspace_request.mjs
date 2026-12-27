import { cancellationError, abortableDelay } from "./workspace_lifecycle.mjs";
import { skillChoiceBinding } from "./workspace_skill_choice.mjs";
import { skillTrialBinding } from "./workspace_skill_trial.mjs";
import { XLSX } from "./workspace_shared_files.mjs";

const hostViews = new Set([
  "/api/today", "/api/daily-comparison",
  "/api/current", "/api/history", "/api/tasks", "/api/tasks/history", "/api/tasks/projections",
  "/api/artifacts/history", "/api/events", "/api/events/stream", "/api/timeline", "/api/timeline/stream",
  "/api/skill-conversation", "/api/chat/dispatches", "/api/chat/history", "/api/gateway", "/api/credential-health",
]);

export function workspaceViewPath(path, instanceId) {
  if (!instanceId || !hostViews.has(path.split("?", 1)[0])) return path;
  return path + (path.includes("?") ? "&" : "?") + "view_instance=" + encodeURIComponent(instanceId);
}

function readCookieValue(name, document) {
  const prefix = `${name}=`;
  return (
    (document?.cookie || "")
      .split(";")
      .map((item) => item.trim())
      .find((item) => item.startsWith(prefix))
      ?.slice(prefix.length) || ""
  );
}

export function sendClientDiagnostic(payload, { fetch = globalThis.fetch, document = globalThis.document } = {}) {
  const csrf = readCookieValue("agentbridge_workspace_csrf", document);
  return fetch("/api/client-diagnostics", {
    method: "POST",
    keepalive: true,
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      ...(csrf ? { "X-AgentBridge-CSRF": csrf } : {}),
    },
    body: JSON.stringify(payload),
  });
}

export function createWorkspaceRequests({ fetch = globalThis.fetch, document, getScope, getViewInstance = () => null,
  addLiveProgress, getPage=()=>null, timers = globalThis }) {
  async function api(path, options = {}) {
    if (path==="/api/conversations" && getPage()) {
      options={...options,method:"POST",csrf:true,body:{...(options.body||{action:"read"}),webPage:getPage()}};
    }
    const scope = options.scope || getScope();
    const { controller, release } = scope.controller();
    let timeout, timedOut = false;
    const abort = () => controller.abort();
    if (options.signal?.aborted) controller.abort();
    options.signal?.addEventListener("abort", abort, { once: true });
    try {
    scope.assertCurrent();
    if (controller.signal.aborted) throw cancellationError();
    const headers = { Accept: "application/json" };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (options.csrf) {
      headers["X-AgentBridge-CSRF"] = cookieValue(
        "agentbridge_workspace_csrf",
      );
    }
    const receive = (async () => {
    const target = (options.method || "GET") === "GET" ? workspaceViewPath(path, getViewInstance()) : path;
    const response = await fetch(target, {
      method: options.method || "GET",
      headers,
      credentials: "same-origin",
      signal: controller.signal,
      body:
        options.body === undefined ? undefined : JSON.stringify(options.body),
    });
    const payload = await response.json().catch(() => ({}));
    return {response, payload};
    })();
    const {response, payload} = options.timeoutMs ? await Promise.race([receive, new Promise((_, reject) => {
      timeout = timers.setTimeout(() => {
        timedOut = true; controller.abort();
        reject(Object.assign(new Error("等待应答已超时，请恢复本次请求；后台任务可能仍在处理。"), {code:"WORKSPACE_REQUEST_TIMEOUT"}));
      }, options.timeoutMs);
    })]) : await receive;
    scope.assertCurrent();
    if (controller.signal.aborted) throw cancellationError();
    if (!response.ok) {
      const error = new Error(
        payload?.error?.message || payload?.error?.code || "请求失败",
      );
      error.code = payload?.error?.code;
      error.status = response.status;
      if (payload?.feedback) error.feedback = payload.feedback;
      throw error;
    }
    return payload;
    } catch (error) {
      if (timedOut && scope.current()) throw Object.assign(new Error("等待应答已超时，请恢复本次请求；后台任务可能仍在处理。"), {code:"WORKSPACE_REQUEST_TIMEOUT"});
      if (!scope.current() || controller.signal.aborted) throw cancellationError();
      throw error;
    } finally {
      timers.clearTimeout(timeout);
      release();
      options.signal?.removeEventListener("abort", abort);
    }
  }

  function cookieValue(name) {
    return readCookieValue(name, document);
  }

  async function fetchChatStreamResponse({
    message,
    idempotencyKey,
    attachments,
    skillTrial,
    skillChoice,
    activeStream,
    hostSelection,
  }) {
    if (skillChoice && (skillTrial || hostSelection?.continuationTaskId)) {
      throw new Error("试用和继续原任务时不能更换业务助手。");
    }
    const request = {
      method: "POST",
      headers: {
        Accept: "text/event-stream",
        "Content-Type": "application/json",
        "X-AgentBridge-CSRF": cookieValue("agentbridge_workspace_csrf"),
      },
      credentials: "same-origin",
      signal: activeStream.controller.signal,
      body: JSON.stringify({
        message,
        idempotencyKey,
        ...hostSelection,
        ...(hostSelection?.conversation && getPage() ? {conversation:{...hostSelection.conversation,webPage:getPage()}}:{}),
        ...(skillTrial ? {skillTrial: skillTrialBinding(skillTrial)} : {}),
        ...(skillChoice ? {skillChoice: skillChoiceBinding(skillChoice)} : {}),
        attachments: attachments.map((item) => ({
          type: item.mimeType === "application/pdf" || item.mimeType === XLSX ? "document" : "image",
          mimeType: item.mimeType,
          fileName: item.fileName,
          content: item.content,
        })),
      }),
    };
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        if (request.signal.aborted) throw cancellationError();
        // Older servers must return 404, never silently treat a trial as chat.
        const response = await fetch(skillTrial ? "/api/skill-trials/send-stream" : "/api/chat/send-stream", request);
        if (request.signal.aborted) throw cancellationError();
        return response;
      } catch (error) {
        if (request.signal.aborted) throw cancellationError();
        const canRetry =
          attempt === 0 &&
          error instanceof TypeError &&
          !activeStream.controller.signal.aborted;
        if (!canRetry) throw error;
        addLiveProgress(
          idempotencyKey,
          "\u7f51\u7edc\u8fde\u63a5\u77ed\u6682\u4e2d\u65ad\uff0c\u6b63\u5728\u6062\u590d",
          "active",
        );
        await abortableDelay(350, request.signal);
      }
    }
    throw new TypeError("chat stream connection failed");
  }

  return { api, fetchChatStreamResponse };
}

import { isCancellation } from "./workspace_lifecycle.mjs";

const TOAST_LIFETIME_MS = 5200;
const PRESERVED_TOAST_MIN_MS = 1500;

export function createFeedback({ document, $, state, lifecycle, getScope }) {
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

  function armDismiss(item, normalizedKey, durationMs, scope = getScope()) {
    lifecycle.clearTimer(item.dismissTimer);
    item.toastExpiresAt = Date.now() + durationMs;
    item.dismissTimer = scope.timeout(() => {
      item.remove();
      state.toasts.delete(normalizedKey);
    }, durationMs);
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
    armDismiss(item, normalizedKey, TOAST_LIFETIME_MS);
  }

  function preserveToasts(nextScope = getScope()) {
    const now = Date.now();
    for (const [key, item] of [...state.toasts.entries()]) {
      if (!item?.isConnected) {
        state.toasts.delete(key);
        continue;
      }
      const remaining = Math.max(
        PRESERVED_TOAST_MIN_MS,
        Math.min(TOAST_LIFETIME_MS, (item.toastExpiresAt || (now + TOAST_LIFETIME_MS)) - now),
      );
      armDismiss(item, key, remaining, nextScope);
    }
  }

  function clearToasts() {
    for (const item of state.toasts.values()) {
      lifecycle.clearTimer(item?.dismissTimer);
    }
    state.toasts.clear();
    $("#toast-region")?.replaceChildren();
  }

  function emptyState(text) {
    const item = document.createElement("div");
    item.className = "empty-state";
    item.textContent = text;
    return item;
  }

  return { setBusy, showAuthError, friendlyError, toast, preserveToasts, clearToasts, emptyState };
}

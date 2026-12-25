import { isCancellation } from "./workspace_lifecycle.mjs";

export function createAuth({ $, state, api, lifecycle, getScope, setBusy, showAuthError, friendlyError, enterWorkspace }) {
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
    state.enrollmentTimer = getScope().interval(async () => {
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

  return {
    showAuth,
    switchAuth,
    login,
    startEnrollment,
    restoreEnrollment,
    renderEnrollmentPending,
    pollEnrollment,
    renderEnrollmentConfirmed,
    completeEnrollment,
  };
}

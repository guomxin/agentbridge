import {isCancellation} from "./workspace_lifecycle.mjs";

export function personalCommand(api, scope, method, action, fields = {}) {
  return api("/api/personal-methods", {method:"POST", csrf:true, scope, body:{
    action, draft_id:method.draft_id, expected_revision:method.revision, expected_event:method.event_id,
    request_key:crypto.randomUUID(), ...fields,
  }});
}

// Personal material never passes through the chat composer, chat history or sample runner.
export function createPersonalMethods({document, $, state, api, getScope, profileLabel}) {
  const panel = $("#personal-methods"), list = $("#personal-method-list");
  const dialog = $("#personal-runner"), material = $("#personal-material");
  const status = $("#personal-status"), output = $("#personal-output"), submit = $("#personal-submit");
  let current = null, items = [];
  const element = (tag, value) => {
    const el = document.createElement(tag);
    el.textContent = value;
    return el;
  };

  function open(item) {
    const scope = getScope().replace("personal-run");
    current = scope;
    const {default_instance_id:instanceId, revision:expectedRevision, items:hosts} = state.hostChoices || {};
    const host = hosts?.find(h => h.instance_id === instanceId && h.selectable);
    $("#personal-title").textContent = item.name + " · 修订 " + item.revision + " · " + profileLabel(item.profile, "text");
    $("#personal-host").textContent = host ? "当前宿主 · " + host.display_name : "请先选择可用宿主。";
    submit.disabled = !host;
    material.disabled = false;
    scope.defer(() => {
      current = null;
      if (dialog.open) dialog.close();
      material.value = status.textContent = output.textContent = "";
      $("#personal-title").textContent = $("#personal-host").textContent = "";
      $("#personal-form").onsubmit = null;
    });
    $("#personal-form").onsubmit = async event => {
      event.preventDefault();
      if (!scope.current() || submit.disabled) return;
      const message = material.value.trim();
      if (!message) { status.textContent = "请填写要处理的文字。"; return; }
      const sameHost = () => state.hostChoices?.default_instance_id === instanceId &&
        state.hostChoices.revision === expectedRevision && !state.hostChanging;
      if (!sameHost()) { status.textContent = "当前宿主已变化，请重新打开个人方法。"; return; }
      submit.disabled = material.disabled = true;
      output.textContent = "";
      status.textContent = "正在处理文字…";
      try {
        const result = await personalCommand(api, scope, item, "run", {message, instanceId, expectedRevision});
        scope.assertCurrent();
        if (!sameHost() || result.execution !== "tool_free_completion" || result.origin?.instance !== instanceId ||
            result.origin.channel !== "workspace" || result.draft_id !== item.draft_id ||
            result.revision !== item.revision || result.profile !== item.profile) {
          throw new Error("无法核实当前方法与宿主，请关闭后刷新。");
        }
        status.textContent = "已完成 · " + host.display_name + " · 仅处理文字，请核对结果。";
        output.textContent = result.text;
      } catch (error) {
        if (scope.current() && !isCancellation(error)) status.textContent = error.message;
      } finally {
        if (scope.current()) submit.disabled = material.disabled = false;
      }
    };
    dialog.showModal();
    material.focus();
  }

  function render() {
    const query = $("#skill-search").value.trim().toLocaleLowerCase();
    list.replaceChildren();
    for (const item of items) {
      if (!([item.name, item.description, profileLabel(item.profile, "text")].join(" ").toLocaleLowerCase().includes(query))) continue;
      const card = document.createElement("article");
      card.className = "skill-card";
      const use = element("button", "使用个人方法");
      use.type = "button";
      use.className = "secondary";
      use.onclick = () => open(item);
      card.append(element("h4", item.name), element("p", item.description),
        element("p", "修订 " + item.revision + " · " + profileLabel(item.profile, "text")), use);
      list.append(card);
    }
    panel.hidden = !list.children.length || $("#skill-order").value !== "all";
  }

  function reset() {
    current?.dispose();
    items = [];
    panel.hidden = true;
    list.replaceChildren();
  }

  async function load() {
    const scope = getScope().replace("personal-methods");
    reset();
    try {
      const result = await api("/api/personal-methods", {scope});
      scope.assertCurrent();
      items = result.items;
      render();
    } catch (error) {
      if (!scope.current() || isCancellation(error)) return;
      panel.hidden = false;
      list.replaceChildren(element("p", "个人方法暂时无法加载，请刷新。"));
    }
  }

  dialog.addEventListener("close", () => { if (!dialog.open) current?.dispose(); });
  $("#personal-close").onclick = () => current?.dispose();
  return {load, reset, render};
}

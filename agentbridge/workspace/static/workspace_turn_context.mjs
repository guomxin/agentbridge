// Tab-local draft ownership. The server validates the signed projection again.
export function createTurnContext({state, document, $, getScope, api, toast, executeChatMessage}) {
  const input = $("#chat-form textarea[name='message']");
  const bar = $("#composer-context");
  const drafts = new Map();
  let focus, quote, pinned, lastView, revision, detached = false;

  const latest = () => state.conversation;
  const ticket = m => m?.seq / 2;
  const scopeKey = () => focus?.task?.taskId || (detached ? "detached" : "conversation");
  const isTask = m => m?.task && ["single", "batch", "fill", "preview"].includes(m.task.kind);
  function current() {
    const rows = latest()?.messages || [];
    if (focus) return rows.findLast(m => m.role === "assistant" && m.task?.taskId === focus.task.taskId);
    const tail = rows.at(-1);
    return !detached && tail?.role === "assistant" && isTask(tail) ? tail : null;
  }
  function snapshot() {
    const context = latest()?.context;
    if (!context) return;
    const selected = focus && current();
    return {...context, ...(quote ? {reply:ticket(quote)} :
      focus ? {focus:ticket(selected || focus)} : detached ? {detached:true} : {})};
  }
  function reset() {
    drafts.clear();
    detached = false;
    focus = quote = pinned = lastView = revision = null;
    bar.hidden = true;
    bar.replaceChildren();
  }
  function button(label, click) {
    const el = document.createElement("button");
    el.type = "button";
    el.className = "secondary";
    el.textContent = label;
    el.addEventListener("click", click);
    return el;
  }
  function change(next, exit = false) {
    if (state.activeStreams.size || state.conversationBlocked || state.hostChanging) return;
    if (state.composerSkillChoice || state.composerAttachments.length) {
      return toast("请先移除本轮助手或附件，再切换事项。", true);
    }
    const from = scopeKey();
    if (input.value) drafts.set(from, {value:input.value, pinned, quote});
    else drafts.delete(from);
    focus = next;
    detached = exit;
    const saved = drafts.get(scopeKey());
    input.value = saved?.value || "";
    pinned = saved?.pinned;
    quote = saved?.quote;
    render();
    input.focus?.();
  }
  function reply(message) {
    if (state.activeStreams.size || state.conversationBlocked || state.hostChanging) return;
    if (focus && message.task?.taskId !== focus.task.taskId) {
      return toast("这条消息与当前事项不同，请先退出当前事项或切回对应任务。", true);
    }
    quote = message;
    pinned = snapshot();
    render();
    input.focus?.();
  }
  function render() {
    bar.replaceChildren();
    bar.hidden = true;
    const conversation = latest();
    if (!conversation?.activeId || !conversation.context || state.conversationBlocked) return;
    if (revision && revision !== conversation.revision) reset();
    revision = conversation.revision;
    const view = conversation.context;
    const active = pinned?.focus || pinned?.reply || (!pinned?.detached && pinned?.seen.at(-1)?.[0]);
    const selected = pinned ? conversation.messages.find(m => m.seq === active * 2) : current();
    const row = quote || selected;
    const task = row?.task;
    if (quote || isTask(row) || focus || detached || drafts.size) {
      const label = document.createElement("span");
      label.textContent = quote ? "引用 · " + (task?.title || quote.text).slice(0, 48) :
        isTask(row) ? "当前事项 · " + task.title + " · " + task.code :
        focus ? "原事项已更新，请重新选择" : detached ? "已退出当前事项" : "会话草稿";
      bar.hidden = false;
      bar.append(label);
      if (quote) bar.append(button("取消引用", () => { quote = pinned = null; render(); }));
      else if (isTask(row) || focus) bar.append(button("退出事项", () => change(null, true)));
      if (detached || focus) bar.append(button("返回会话", () => change(null)));
    }
    if (view.viewId && view.viewId !== lastView && view.seen.length) {
      lastView = view.viewId;
      const scope = getScope();
      void api("/api/conversations", {scope, method:"POST", csrf:true, timeoutMs:10000,
        body:{action:"present", expectedRevision:conversation.revision, context:view}})
        .catch(() => { if (scope.current() && lastView === view.viewId) lastView = null; });
    }
  }
  async function documentCommand(text, source) {
    if (state.activeStreams.size || state.conversationBlocked || state.hostChanging) return;
    const context = latest()?.context;
    if (!context || !latest().messages.some(m => m.seq === source.seq && m.text === source.text)) {
      return toast("原文已变化，请刷新后再选择。", true);
    }
    await executeChatMessage(text, undefined, [], undefined, undefined, undefined, undefined, undefined,
      {...context, reply:ticket(source)});
  }
  function versionMenu(message) {
    const version = message.document;
    const menu = document.createElement("details");
    const summary = document.createElement("summary");
    const labels = {current:"当前", previous:"历史", alternative:"待选择"};
    summary.textContent = "文稿 " + version.id + " · 第 " + version.version + " 版 · " +
      labels[version.state] + " · 查看版本";
    menu.append(summary);
    menu.addEventListener("toggle", () => {
      if (!menu.open) return;
      const entries = latest().messages.filter(m => m.document?.id === version.id);
      const list = document.createElement("div");
      list.className = "shared-versions";
      for (const item of entries.reverse()) {
        const row = document.createElement("div");
        const v = item.document;
        const label = document.createElement("span");
        label.textContent = "第 " + v.version + " 版 · " + labels[v.state] + "　" + item.text.slice(0,60);
        row.append(label, button("引用此版", () => { menu.open=false; reply(item); }));
        if (v.state !== "current") row.append(button("设为当前", () =>
          documentCommand("切回文稿 " + v.id + " 第 " + v.version + " 版", item)));
        list.append(row);
      }
      menu.replaceChildren(summary, list);
    });
    return menu;
  }
  function actions(node, message) {
    if (!latest()?.context || message.role !== "assistant") return;
    const group = document.createElement("div");
    group.className = "shared-message-context";
    group.append(button("引用这条", () => reply(message)));
    if (isTask(message)) group.append(button("切回此事项", () => change(message)));
    if (message.document) group.append(versionMenu(message));
    else if (message.canSaveDocument) group.append(button("保留为文稿", () =>
      documentCommand("保留为文稿", message)));
    node.append(group);
  }
  function bind() {
    input.addEventListener("input", () => {
      if (!latest()?.context) return;
      if (input.value && !pinned) pinned = snapshot();
      if (!input.value && !quote) pinned = null;
      render();
    });
  }
  function sent() {
    drafts.delete(scopeKey());
    pinned = quote = null;
    render();
  }
  return {reset, render, actions, bind, sent, selection:() => pinned || snapshot()};
}

// Tab-local draft ownership. The server validates the signed projection again.
export function createTurnContext({state, document, $, getScope, api, toast}) {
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
  function actions(node, message) {
    if (!latest()?.context || message.role !== "assistant") return;
    const group = document.createElement("div");
    group.className = "shared-message-context";
    group.append(button("引用这条", () => reply(message)));
    if (isTask(message)) group.append(button("切回此事项", () => change(message)));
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

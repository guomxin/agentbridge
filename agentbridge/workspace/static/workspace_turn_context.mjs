import { markWorkspaceTiming, reportClientDiagnostic } from "./workspace_performance.mjs";

// Tab-local draft ownership. The server validates the signed projection again.
export function createTurnContext({state, document, $, getScope, api, toast, executeChatMessage, resetComposer,
  appendItems, renderedItems}) {
  const input = $("#chat-form textarea[name='message']");
  const bar = $("#composer-context");
  const drafts = new Map();
  const skip = $("#skip-memory");
  const controls = ["noFetch", "previewOnly"];
  const limits = () => Object.fromEntries(controls.filter(k => $("#" + k)?.checked).map(k => [k, true]));
  const hasControls = () => skip.checked || controls.some(k => $("#" + k)?.checked);
  function syncLimitsSummary() {
    const count = controls.filter(k => $("#" + k)?.checked).length;
    const summary = $("#turn-limits-open");
    if (summary) summary.textContent = count ? `本轮限制 · ${count}` : "本轮限制";
    const menu = $("#turn-limits");
    if (menu?.classList?.toggle) menu.classList.toggle("has-active", count > 0);
  }
  function restoreControls(saved) {
    skip.checked = Boolean(saved?.skip);
    for (const key of controls) {
      const box = $("#" + key);
      if (box) box.checked = saved?.limits?.[key] === true;
    }
    syncLimitsSummary();
  }
  const history = $("#conversation-history");
  const page = $("#history-page");
  const tab = globalThis.crypto.randomUUID();
  let intents = Promise.resolve(true), switching, intentSeq = 0, renderSeq = 0;
  function projection(view, messages) {
    if (view.viewProtocol !== 2) return {};
    const visible = messages.filter(m => m.role === "assistant" && !m.readOnlyHistory).map(ticket);
    const items = view.items && renderedItems(view.window ? page : $("#chat-messages"));
    return {render:{page:tab, sequence:++renderSeq, visible, ...(items ? {items} : {})}};
  }
  let focus, quote, pinned, owner, receipt, detached = false;
  let retrySeed = null;
  const isRetrySeed = () => Boolean(retrySeed && input.value === retrySeed.command);

  const latest = () => state.conversation;
  const ticket = m => m?.seq / 2;
  const scopeKey = () => focus?.task?.taskId || (detached ? "detached" : "conversation");
  const isTask = m => m?.task && ["single", "batch", "fill", "preview"].includes(m.task.kind);
  const canContinue = m => isTask(m) && ["active","running","waiting_user"].includes(m.task.status);
  function current() {
    const rows = latest()?.messages || [];
    if (focus) return rows.findLast(m => m.role === "assistant" && m.task?.taskId === focus.task.taskId);
    const tail = rows.at(-1);
    return !detached && tail?.role === "assistant" && canContinue(tail) ? tail : null;
  }
  function snapshot() {
    const context = latest()?.context;
    if (!context) return;
    const selected = focus && current();
    return {...context, ...(quote ? {reply:ticket(quote)} :
      focus ? {focus:ticket(selected || focus)} : detached ? {detached:true} : {})};
  }
  // A settings change fences requests, but does not transfer an unsent draft.
  // A new conversation or a clear (new epoch) is a different owner.
  function owns(conversation) {
    const id = conversation?.activeId;
    const epoch = conversation?.conversations.find(c => c.id === id)?.epoch;
    return owner?.account === state.account && owner?.id === id && owner?.epoch === epoch;
  }
  function leaving(conversation) {
    return owner?.account === state.account && Boolean(owner) && !owns(conversation);
  }
  function adopt(conversation) {
    if (owner && !owns(conversation)) {
      const discarded = input.value || hasDraft();
      reset();
      input.value = "";
      state.composerAttachments = [];
      if (discarded) toast("会话已切换或清空，原草稿未带入。", true);
    }
    owner = {account:state.account, id:conversation.activeId,
      epoch:conversation.conversations.find(c => c.id === conversation.activeId)?.epoch};
  }
  function suspend() {
    if (isRetrySeed()) {
      input.value = "";
      pinned = null;
    }
    retrySeed = null;
    receipt?.scope.dispose();
    receipt = null;
    $("#memory-skip").hidden=true;
    const limitsMenu = $("#turn-limits");
    limitsMenu.hidden = true;
    limitsMenu.open = false;
    if (history.open) history.close();
    page.replaceChildren();
    bar.hidden = true;
    bar.replaceChildren();
  }
  function reset() {
    suspend();
    drafts.clear();
    restoreControls();
    state.turnNeedsReview = state.hasTurnDraft = false;
    state.restoredDraftNotice = null;
    detached = false;
    focus = quote = pinned = owner = switching = null;
  }
  function hasDraft() {
    return Boolean(input.value || drafts.size || quote || hasControls());
  }
  function pin(context = snapshot(), historyPage = false) {
    const row = quote || current();
    pinned = context && {context, historyPage, receipt, revision:latest().revision, taskId:isTask(row) ? row.task.taskId : null};
  }
  function verified(view) {
    if (!pinned) return !focus || Boolean(current());
    const old = pinned.context;
    const target = old.reply || old.focus;
    const sameRevision = pinned.revision === latest().revision;
    if (pinned.historyPage) return sameRevision && old.viewId === view.viewId;
    if (sameRevision && old.viewId === view.viewId) {
      if (pinned.receipt && !pinned.receipt.scope?.current?.() && receipt?.id === view.viewId && receipt.scope?.current?.()) {
        pinned = {...pinned, receipt};
      }
      return true;
    }
    const anchor = target || (!old.detached && old.seen.at(-1)?.[0]);
    if (anchor) {
      const version = old.seen.find(([id]) => id === anchor)?.[1];
      if (!version || !view.seen.some(([id, hash]) => id === anchor && hash === version)) return false;
    }
    // Preserve the signed, original window on normal polling. Only replace
    // its signature after a cursor change, or when the pinned receipt was
    // disposed (e.g. host switch) and the new view matches the same seen set.
    const receiptDisposed = Boolean(pinned.receipt && !pinned.receipt.scope?.current?.());
    const {items, ...previous} = old;
    if (!sameRevision) {
      if (!target && !old.detached && JSON.stringify(old.seen) !== JSON.stringify(view.seen)) return false;
      pin({...previous, ...view});
    } else if (receiptDisposed && old.viewId !== view.viewId) {
      if (target || old.detached || JSON.stringify(old.seen) === JSON.stringify(view.seen)) {
        pin({...previous, ...view});
      }
    }
    return true;
  }
  function acknowledge(view) {
    if (!view.viewId || !view.seen.length || !getScope().current() ||
        (receipt?.id === view.viewId && receipt.scope.current())) return;
    receipt?.scope.dispose();
    const scope = getScope().child();
    const body = {action:"present", expectedRevision:latest().revision, context:view,
      ...projection(view, latest().messages)};
    let resolve;
    const ready = new Promise(done => { resolve=done; });
    scope.defer?.(() => resolve());
    async function report(attempt=0) {
      if (!scope.current() || state.conversationBlocked || latest()?.context?.viewId !== view.viewId) return;
      try {
        const ack = await api("/api/conversations", {scope, method:"POST", csrf:true, timeoutMs:10000, body});
        if (!body.render) return resolve(view);
        if (ack?.recorded && ack.rendered?.page === tab && ack.rendered.sequence === body.render.sequence) {
          return resolve(ack.rendered);
        }
      } catch (error) {
        if (!scope.current() || state.conversationBlocked || latest()?.context?.viewId !== view.viewId) return;
        const temporary = !error.status || error.status >= 500 || [408,429].includes(error.status);
        if (attempt < 2 && temporary && error.code !== "CONVERSATION_CHANGED") {
          scope.timeout(() => report(attempt+1), attempt ? 3000 : 750);
          return;
        }
      }
      resolve();
      markWorkspaceTiming("present_ack_timeout", {status: "ack_failed"});
      reportClientDiagnostic({event: "present_ack_timeout", reason: "ack_failed"});
      toast("未能确认网页展示记录。请刷新后重新选择。", true);
    }
    receipt = {id:view.viewId, scope, ready};
    if (pinned && pinned.context.viewId === view.viewId) {
      pinned = {...pinned, receipt};
    }
    void report();
  }
  async function prepare(override) {
    const view = override || selection();
    if (view?.viewProtocol !== 2 || !view.seen.length) return view;
    const original = receipt?.id === view.viewId ? receipt : pinned?.receipt;
    const ack = original?.id === view.viewId && await original.ready;
    if (!ack || (!(await intents) && (view.focus || pinned?.taskId))) {
      markWorkspaceTiming("receipt_disposed", {status: "missing_ack"});
      reportClientDiagnostic({event: "receipt_disposed", reason: "missing_ack"});
      throw new Error("未能确认本页的展示或事项选择，请刷新后重新核对。");
    }
    return {...view,...ack};
  }
  function button(label, click) {
    const el = document.createElement("button");
    el.type = "button";
    el.className = "secondary";
    el.textContent = label;
    el.addEventListener("click", click);
    return el;
  }
  // Intent can cause a cross-tab conflict. It never acknowledges a delivery.
  function intent(next, releaseOnly = false) {
    const scope = getScope();
    const context = {...latest().context, ...(next ? {focus:ticket(next)} : {detached:true})};
    const body = {action:"taskFocus", page:tab, expectedRevision:latest().revision, context, releaseOnly,
      intentSeq:++intentSeq};
    const original = receipt;
    intents = intents.then(async () => {
      if (context.viewProtocol === 2) {
        const ack = original?.id === context.viewId && await original.ready;
        if (!ack) throw new Error();
        body.context = {...context,...ack};
      }
      if (!scope.current()) return false;
      const ack = await api("/api/conversations", {scope, method:"POST", csrf:true, timeoutMs:10000, body});
      if (context.viewProtocol === 2 && (!ack?.recorded || ack.intentSeq !== body.intentSeq)) throw new Error();
      return true;
    }).catch(() => {
      if (scope.current()) toast("仅本页选择，跨端请重新选择。", true);
      return false;
    });
  }
  function change(next, exit = false) {
    if (state.activeStreams.size || state.conversationBlocked || state.hostChanging) return;
    if (state.composerSkillChoice || state.composerAttachments.length) {
      return toast("请先移除本轮助手或附件，再切换事项。", true);
    }
    switching = null;
    intent(next, !next && !exit);
    const from = pinned?.taskId || scopeKey();
    const reselected = state.turnNeedsReview && next && !quote && next.task.taskId === pinned?.taskId;
    const implicit = reselected && !focus && !drafts.has(next.task.taskId);
    if (!implicit && (input.value || quote || hasControls())) drafts.set(from, {value:input.value, pinned, quote, skip:skip.checked, limits:limits()});
    else drafts.delete(from);
    focus = next;
    detached = exit;
    if (implicit) {
      pin();
      render();
      input.focus?.();
      return;
    }
    const key = !next && !exit && !drafts.has("conversation") && current() ? current().task.taskId : scopeKey();
    const saved = drafts.get(key);
    drafts.delete(key);
    input.value = saved?.value || "";
    pinned = saved?.pinned;
    quote = saved?.quote;
    restoreControls(saved);
    if (next && !quote && (!saved || reselected)) pin();
    else if (next && !quote && pinned?.taskId === next.task.taskId && !pinned.context.focus) {
      // Promote the original signed anchor, never a newer revision seen on return.
      pinned.context = {...pinned.context,focus:pinned.context.seen.at(-1)[0]};
    }
    render();
    input.focus?.();
  }
  function reply(message, source) {
    if (state.activeStreams.size || state.conversationBlocked || state.hostChanging) return;
    const ownerTask = focus?.task?.taskId || pinned?.taskId;
    if (ownerTask && message.task?.taskId !== ownerTask) {
      return toast("这条消息与当前事项不同，请先取消关联或切回对应任务。", true);
    }
    quote = message;
    pin(source ? {...snapshot(),quotation:source} : snapshot(), Boolean(source));
    render();
    input.focus?.();
  }
  function render() {
    bar.replaceChildren();
    bar.hidden = true;
    const conversation = latest();
    const limitsMenu = $("#turn-limits");
    limitsMenu.hidden = !conversation?.activeId || Boolean(state.composerSkillTrial || state.conversationBlocked);
    if (limitsMenu.hidden) limitsMenu.open = false;
    syncLimitsSummary();
    if (!conversation?.activeId || !conversation.context || state.conversationBlocked) return;
    adopt(conversation);
    if (retrySeed && !isRetrySeed()) retrySeed = null;
    if (isRetrySeed() && !conversation.messages.some(m => m.seq === retrySeed.seq && m.logRetry === retrySeed.command)) {
      retrySeed = null;
      input.value = "";
      pinned = null;
      toast("原查询已不可用，请重新选择条件。", true);
    }
    if (focus && current() && !canContinue(current()) && !input.value && !quote && !hasControls()) {
      focus = pinned = switching = null;
      intent(null, true);
    }
    if (switching && !pinned && !input.value && !state.activeStreams.size) {
      const target = conversation.messages.find(m => m.contextUsage?.taskSwitch === switching);
      if (isTask(target)) return change(target);
    }
    $("#memory-skip").hidden=!conversation.memoryReading && !skip.checked;
    const view = conversation.context;
    state.turnNeedsReview = !verified(view);
    state.hasTurnDraft = hasDraft() || Boolean(focus || detached);
    const form = $("#chat-form");
    const locked = Boolean(form.inert || state.conversationBlocked || state.hostChanging);
    const sendButton = $("#chat-form .send-button");
    if (sendButton) sendButton.disabled = Boolean(locked || state.turnNeedsReview || state.hostBlocked || input.disabled);
    const frozen = pinned?.context;
    const active = frozen?.focus || frozen?.reply || (!frozen?.detached && frozen?.seen.at(-1)?.[0]);
    const selected = pinned ? conversation.messages.find(m => m.seq === active * 2) : current();
    const row = quote || selected;
    const task = row?.task;
    const moved = pinned?.taskId && canContinue(row) && pinned.taskId !== current()?.task?.taskId;
    if (state.turnNeedsReview || quote || focus || moved || drafts.size) {
      const label = document.createElement("span");
      label.textContent = state.turnNeedsReview ? "原文或事项已变化，请重新选择后再发送" :
        quote ? "引用 · " + (task?.title || quote.text).slice(0, 48) + (task?.card?.progress ? " · " + task.card.progress : "") :
        canContinue(row) && (focus || pinned?.taskId) ? "正在回复 · " + task.title :
        focus ? "原事项已更新，请重新选择" : detached ? "草稿已暂存，切回对应单据可继续编辑" : "会话草稿";
      bar.hidden = false;
      bar.append(label);
      if (quote) bar.append(button("取消引用", () => {
        if (state.turnNeedsReview) focus = null;
        quote = pinned = null;
        if (input.value) {
          if (!focus) detached = true;
          pin();
        }
        render();
      }));
      else if ((pinned?.taskId && canContinue(row)) || focus) bar.append(button("取消关联", () => change(null, true)));
      if (focus && drafts.has("conversation")) bar.append(button("返回会话", () => change(null)));
      if (state.turnNeedsReview && !quote && !focus) {
        bar.append(button("不关联事项", () => { detached = true; intent(null); pin(); render(); }));
      }
    } else if (state.restoredDraftNotice && input.value.trim()) {
      const label = document.createElement("span");
      label.textContent = "已恢复暂存草稿";
      bar.hidden = false;
      bar.append(label, button("清空草稿", () => {
        state.restoredDraftNotice = null;
        input.value = "";
        resetComposer?.();
        pinned = null;
        render();
        input.dispatchEvent?.(new Event("input"));
        input.focus?.();
      }));
    }
    acknowledge(view);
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
      list.append(button("查看全部版本", () => documentCommand("查看文稿版本",message)));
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
  async function older(before, source = null) {
    const scope = getScope();
    const {activeId,revision} = latest();
    try {
      const result = await api("/api/conversations", {method:"POST",scope,csrf:true,
        body:{action:"history", conversationId:activeId, expectedRevision:revision, before}});
      scope.assertCurrent();
      if (latest()?.activeId !== result.activeId || revision !== result.revision || !result.context) return;
      page.replaceChildren();
      if (!source && result.earlier) page.append(button("继续向前查看", () => older(result.earlier)));
      const messages = source ? result.messages.filter(m => Math.ceil(m.seq/2) === source) : result.messages;
      if (!messages.length) page.append("此范围内没有可以查看的原文。");
      const entries = [];
      let resolveReady;
      const displayPage = {ready: new Promise(done => { resolveReady = done; })};
      try {
        for (const m of messages) {
          const item=document.createElement("article");
          const label=document.createElement("strong");
          label.textContent = "序号 " + m.seq + " · " + (m.role==="user" ? "本人" : m.hostType);
          const text=document.createElement("p");
          text.textContent=m.text;
          item.append(label,text);
          if (m.items) appendItems(item, m, displayPage);
          if (m.role==="assistant" && !m.readOnlyHistory) entries.push([item,m]);
          page.append(item);
        }
        if (!history.open) history.showModal();
        history.scrollTop=0;
        const display = projection(result.context, messages);
        if (!display.render) { resolveReady(null); return toast("请刷新工作台后再引用历史。",true); }
        const ack = await api("/api/conversations", {method:"POST",scope,csrf:true,
          body:{action:"present", expectedRevision:revision, context:result.context,...display}});
        scope.assertCurrent();
        if (!history.open || latest()?.activeId !== activeId || revision !== latest().revision) {
          resolveReady(null);
          return;
        }
        if (!ack?.recorded || ack.rendered?.page !== tab || ack.rendered.sequence !== display.render.sequence) {
          resolveReady(null);
          return toast("无法确认历史展示，请重新打开。", true);
        }
        displayPage.context = ack.rendered;
        resolveReady(ack.rendered);
        for (const [item,m] of entries) item.append(button("引用这条", () => {
          history.close();
          reply(m,ack.rendered);
        }));
      } catch (innerError) {
        resolveReady(null);
        throw innerError;
      }
    } catch {
      if (scope.current()) toast("原文已不可用，请刷新共享会话。",true);
    }
  }
  function previous() {
    const before=latest()?.earlier;
    if (!before) return;
    return button("查看更早的消息", () => older(before));
  }
  function weeklyEditor(message) {
    const panel = document.createElement("details");
    panel.className = "weekly-editor";
    const title = document.createElement("summary");
    title.textContent = "编辑并复制周报";
    const note = document.createElement("span");
    note.textContent = "只修改本页副本，不会发送或保存。离开前请复制，修改后请重新核对依据。";
    const area = document.createElement("textarea");
    area.setAttribute("aria-label", "周报草稿副本");
    area.setAttribute("autocomplete", "off");
    area.spellcheck = false;
    area.rows = 10;
    area.value = message.text;
    const id = latest().activeId;
    panel.append(title, note, area, button("复制修改稿", async () => {
      if (!$("#chat-messages").contains(panel) || latest()?.activeId !== id || !latest().messages.some(row =>
        row.seq === message.seq && row.text === message.text && row.skill?.read?.weeklyDraft && !row.readOnlyHistory
      )) return toast("原周报已变化，请重新核对。", true);
      if (!area.value.trim()) return toast("请先填写周报内容。", true);
      try {
        await globalThis.navigator.clipboard.writeText(area.value);
        toast("已复制周报副本。");
      } catch {
        area.focus();
        area.select();
        toast("请手动复制已选中的周报。", true);
      }
    }));
    return panel;
  }
  function retryAction(message) {
    const account = state.account, id = latest().activeId;
    const version = new Map(latest().context.seen).get(ticket(message));
    const command = message.logRetry;
    const unchanged = view => account === state.account && view?.activeId === id && owns(view)
      && version && new Map(view.context?.seen).get(ticket(message)) === version
      && view.messages.some(m => m.role === "assistant" && !m.readOnlyHistory && m.seq === message.seq
        && m.logRetry === command && m.skill?.read?.matching === 0);
    const busy = () => hasDraft() || focus || pinned || current() || state.activeStreams.size
      || state.composerSkillChoice || state.composerSkillTrial || state.composerAttachments.length
      || state.conversationBlocked || state.hostChanging || state.conversationSwitching || state.hostBlocked
      || state.turnNeedsReview || input.disabled || $("#chat-form").inert;
    const blocked = "请先处理输入框中的草稿、附件或已选事项，再修改查询条件。";
    const stale = "原查询已变化或不可用，请刷新后核对。";
    const action = button("修改条件后再查", async () => {
      if (!$("#chat-messages").contains(action) || !unchanged(latest())) return toast(stale, true);
      if (busy()) return toast(blocked, true);
      const scope = getScope();
      action.disabled = true;
      try {
        // Recheck visibility without issuing another business query. The
        // composer may change while the owner-scoped view is in flight.
        const view = await api("/api/conversations", {scope, timeoutMs:15000});
        if (!scope.current()) return;
        if (!$("#chat-messages").contains(action) || !unchanged(view) || !unchanged(latest())) return toast(stale, true);
        if (busy()) return toast(blocked, true);
        retrySeed = {seq:message.seq, command};
        input.value = command;
        pin();
        render();
        input.dispatchEvent?.(new Event("input"));
        input.focus?.();
        toast("已带入上次的查询条件。修改后请手动发送。");
      } catch {
        if (scope.current()) toast(stale, true);
      } finally {
        action.disabled = false;
      }
    });
    return action;
  }
  function actions(node, message) {
    if (!latest()?.context || message.role !== "assistant" || message.readOnlyHistory) return;
    const group = document.createElement("div");
    group.className = "shared-message-context";
    group.append(button("引用这条", () => reply(message)));
    if (canContinue(message)) group.append(button("切回此事项", () => change(message)));
    if (message.skill?.read?.weeklyDraft === true) group.append(weeklyEditor(message));
    if (message.skill?.read?.matching === 0 && message.skill.read.capability === "database.logs.query"
        && typeof message.logRetry === "string" && message.logRetry) group.append(retryAction(message));
    if (message.document) group.append(versionMenu(message));
    else if (message.canSaveDocument) group.append(button("保留为文稿", () =>
      documentCommand("保留为文稿", message)));
    const usage=message.contextUsage;
    if (usage?.quoteSource) {
      const seq = usage.quoteSource;
      group.append(button("已引用第 " + seq + " 条回复", () => older(seq/2+1, seq/2)));
    }
    if (usage?.memorySkipped || usage?.memoryFields?.length) {
      const note=document.createElement("span");
      note.textContent=usage.memorySkipped?"本轮未使用记忆":"已使用 · "+usage.memoryFields.join("、");
      group.append(note);
    }
    if (usage?.rewriteSource || usage?.newLogRead) {
      const note=document.createElement("span");
      note.textContent=usage.newLogRead?"已按新日期重新查询":"仅改写第 "+usage.rewriteSource+" 条总结，未重新查询";
      group.append(note);
    }
    const sources = usage?.summarySources;
    if (sources?.length) {
      const details = document.createElement("details");
      const label=document.createElement("summary");
      label.textContent="使用了 " + sources.length + " 处早期摘要 · 查看依据";
      details.append(label);
      for (const seq of sources) details.append(button("序号 " + (seq-1) + "–" + seq, () => older(seq/2+1, seq/2)));
      group.append(details);
    }
    node.append(group);
  }
  function bind() {
    skip.addEventListener("change", render);
    const limitsMenu = $("#turn-limits");
    limitsMenu.addEventListener("change", render);
    limitsMenu.addEventListener("keydown", event => {
      if (event.key === "Escape" && limitsMenu.open) {
        limitsMenu.open = false;
        $("#turn-limits-open")?.focus?.();
      }
    });
    document.addEventListener?.("click", event => {
      if (limitsMenu.open && event?.target && !limitsMenu.contains?.(event.target)) {
        limitsMenu.open = false;
      }
    });
    $("#history-close").addEventListener("click", () => history.close());
    history.addEventListener("close", () => page.replaceChildren());
    input.addEventListener("input", () => {
      if (!latest()?.context) return;
      if (input.value && !pinned) {
        pin();
        if (!focus && !quote && pinned?.taskId) intent(current());
      }
      if (!input.value && !quote) pinned = null;
      render();
    });
  }
  async function sent(key) {
    drafts.delete(pinned?.taskId || scopeKey());
    restoreControls();
    $("#turn-limits").open = false;
    pinned = quote = null;
    if (focus && key && globalThis.crypto.subtle) {
      const scope = getScope();
      const bytes = new TextEncoder().encode(JSON.stringify([key]));
      const digest = await globalThis.crypto.subtle.digest("SHA-256",bytes);
      if (!scope.current()) return;
      switching = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,"0")).join("");
    }
    render();
  }
  function selection() {
    if (state.turnNeedsReview) return null;
    const context=pinned?.context || snapshot();
    return context && skip.checked ? {...context,skipMemory:true} : context;
  }
  function saveDraft() {
    return {focus,quote,pinned,detached,skip:skip.checked,limits:limits(),drafts:new Map(drafts)};
  }
  function restoreDraft(saved) {
    ({focus,quote,pinned,detached}=saved);
    for (const [id,value] of saved.drafts) drafts.set(id,value);
    restoreControls(saved);
    render();
  }
  return {limits,saveDraft,restoreDraft,locate:seq=>older(seq+1,seq),reset, suspend, adopt, owns, leaving, hasDraft, isRetrySeed, render, actions, bind, sent, previous, selection, prepare};
}

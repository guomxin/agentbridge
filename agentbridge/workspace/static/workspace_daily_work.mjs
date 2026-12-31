import {isCancellation} from "./workspace_lifecycle.mjs";

// The server owns the snapshot and draft. Send references, never copied OA
// text or client-written log content, even when moving to the original task.
export function renderDailyWork({report, body, selection, date, read, results, request, el, button, openTask, invalidate}) {
  const {snapshot, sections} = report;
  const expires = Date.parse(report.expiresAt);
  const complete = report.status === "complete" && report.sources.length === 3 &&
    ["done","sent","logs"].every(key => report.sources.some(s => s.key === key && s.status === "complete")) &&
    typeof snapshot === "string" && Boolean(snapshot) && Number.isFinite(expires);
  const selected = new Set(), inputs = [];
  let preparing = false;

  function stop(message) {
    if (read.current()) {
      read.dispose();
      invalidate(message);
    }
  }
  function current() {
    if (!read.current()) return false;
    const choice = selection();
    if (choice?.default_instance_id !== body.instanceId || choice.revision !== body.expectedRevision || date.value !== body.date) {
      stop("日期或宿主已变化，请重新汇总工作。");
    } else if (complete && expires <= Date.now()) {
      stop("汇总已过期，请重新汇总工作。");
    }
    return read.current();
  }
  if (!current()) return;
  if (Number.isFinite(expires)) read.timeout(() => stop(preparing ? "请在任务记录中核对填写卡，避免重复创建。" :
    "汇总已过期，请重新汇总工作。"), expires - Date.now());

  const actions = el("div", "work-actions");
  const note = el("p", "");
  note.setAttribute("role", "status");
  const preview = button("生成日志草稿", "primary", () => generate(false));
  const handoff = button("带到统一会话", "secondary", () => generate(true));
  const logDate = el("input", "");
  logDate.type = "date";
  logDate.value = body.date;
  logDate.setAttribute("aria-label", "填报日期");
  const label = el("label", "day-controls", "填报日期");
  label.append(logDate);
  logDate.addEventListener("change", clearPreview);
  const draft = el("section", "work-preview");
  actions.append(label, note, preview, handoff);

  function update() {
    handoff.disabled = preview.disabled = !selected.size || !logDate.value;
    note.textContent = selected.size ? `已确认补充 ${selected.size} 项，最多选 20 项。预览不会保存或提交日志。` :
      "请逐项勾选确需补充的工作。对内容相似的事项，先核对已有日志。";
  }
  function toggle(input, ref) {
    if (!current() || preparing) return;
    if (input.checked && selected.size === 20) {
      input.checked = false;
      note.textContent = "每份草稿最多 20 项，请减少所选事项。";
      return;
    }
    if (input.checked) selected.add(ref);
    else selected.delete(ref);
    clearPreview();
  }
  function clearPreview() {
    read.replace("preview").dispose();
    draft.replaceChildren();
    update();
  }
  if (report.pending) results.append(el("p", "today-note", report.pending));
  if (complete) {
    const totals = el("div", "day-totals");
    for (const section of sections) totals.append(el("span", "", section.label + " " + section.items.length));
    results.append(totals);
  }
  for (const section of sections) {
    if (!section.items.length) continue;
    const group = el("details", "work-group");
    const selectable = complete && section.items.some(row => row.selectable);
    group.open = selectable || (section.key === "recorded" && section.items.length <= 8);
    const summary = el("summary", "", section.label);
    summary.append(el("span", "", String(section.items.length)));
    group.append(summary);
    for (const row of section.items) {
      const canSelect = selectable && row.selectable === true;
      const item = el(canSelect ? "label" : "div", "work-entry");
      if (canSelect) {
        const input = el("input", "");
        input.type = "checkbox";
        input.autocomplete = "off";
        input.checked = false;
        input.addEventListener("change", () => toggle(input, row.ref));
        inputs.push(input);
        item.append(input);
      }
      const text = el("div", "work-entry-text");
      text.append(el("strong", "", row.title), el("small", "", [row.ref, row.source].join(" · ")));
      if (row.detail) text.append(el("div", "", row.detail));
      if (row.reason) text.append(el("p", "", row.reason));
      item.append(text);
      group.append(item);
    }
    results.append(group);
  }
  if (inputs.length) {
    update();
    results.append(actions, draft);
  } else {
    results.append(el("p", "today-empty", complete ? "当天没有可选的补充事项。" :
      "未能核实全部来源，暂不能生成草稿。请检查连接和权限后重新汇总。"));
  }

  async function generate(share) {
    if ((share ? handoff : preview).disabled || !current()) return;
    const scope = read.replace("preview");
    const payload = {...body, snapshot, refs:[...selected]};
    if (logDate.value !== body.date) payload.logDate = logDate.value;
    handoff.disabled = preview.disabled = true;
    draft.replaceChildren();
    note.textContent = "正在核对来源并生成日志草稿…";
    try {
      const result = await request("/api/daily-work", scope, {method:"POST", csrf:true, timeoutMs:30000,
        body:share ? {...payload, handoff:true} : payload});
      if (!scope.current() || !current()) return;
      if (result.readOnly !== true || result.date !== body.date || result.snapshot !== snapshot ||
          (result.logDate || body.date) !== logDate.value || (share && !result.sharedSelection) ||
          typeof result.draft !== "string" || !result.draft.trim()) throw new Error();
      handoff.disabled = share;
      note.textContent = share ? "已保留这次勾选。汇总有效期内，可在本人已配对的统一会话中说“预览工作台勾选的日志草稿”。" :
        `已选 ${selected.size} 项。更改选择会清除本次预览。`;
      showDraft(result, scope, payload);
    } catch (error) {
      if (!scope.current() || isCancellation(error)) return;
      if (error.status === 409 || error.status === 403) return stop("汇总或权限已变化，请重新汇总工作。");
      handoff.disabled = preview.disabled = false;
      note.textContent = error.status === 400 ? "所选事项无效或草稿过长，请减少所选事项。" : "无法生成草稿，请核对来源后重试。";
    }
  }

  function showDraft(result, scope, payload) {
    const heading = el("h4", "", logDate.value + " · 工作日志草稿");
    const content = el("textarea", "");
    content.readOnly = true;
    content.value = result.draft;
    content.setAttribute("aria-label", "工作日志草稿正文");
    const hint = el("p", "", result.prepareHint || "草稿仅供预览，尚未保存或提交。");
    hint.setAttribute("role", "status");
    const bar = el("div", "day-controls");
    bar.append(button("复制草稿", "secondary", async () => {
      if (!scope.current() || !current()) return;
      try {
        await navigator.clipboard.writeText(result.draft);
        hint.textContent = "草稿已复制。";
      } catch {
        if (!scope.current()) return;
        content.select();
        hint.textContent = "请手动复制已选中的草稿。";
      }
    }));
    if (result.originalTaskId) {
      bar.append(button("查看原日志填写卡", "secondary", () => {
        if (scope.current() && current()) return openTask(result.originalTaskId);
      }));
    } else if (result.canPrepare === true) {
      const prepare = button("进入填写卡", "primary", async () => {
        if (preparing || !scope.current() || !current()) return;
        preparing = prepare.disabled = true;
        logDate.disabled = handoff.disabled = true;
        for (const input of inputs) input.disabled = true;
        hint.textContent = "正在准备填写卡，尚未提交日志…";
        try {
          const card = await request("/api/daily-work/prepare", scope,
            {method:"POST", csrf:true, timeoutMs:120000, body:payload});
          if (!scope.current() || !current()) return;
          if (!card.taskId) throw new Error();
          await openTask(card.taskId);
        } catch (error) {
          if (scope.current() && !isCancellation(error))
            stop("未确认填写卡状态，请先到任务记录核对，避免重复创建。");
        }
      });
      bar.append(prepare);
    }
    draft.append(heading, content, hint, bar);
    draft.scrollIntoView?.({block:"nearest"});
  }
}

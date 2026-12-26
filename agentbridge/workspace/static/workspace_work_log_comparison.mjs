// Only the private task detail owns the response. Nothing is added to a timeline or task cache.
export function renderWorkLogComparison({document, panel, result, compare, getViewScope}) {
  const choice = result.workLogComparison;
  const taskId = result.task.task_id;
  const el = (tag, text = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  };
  const key = choice?.status === "unchecked" && choice.revision && [taskId, choice.date, choice.revision].join("/");
  if (key && panel.checkKey === key && panel.childElementCount) return;
  panel.disposeCheck?.();
  panel.checkKey = key;
  panel.replaceChildren();
  panel.hidden = !choice?.readOnly;
  if (panel.hidden) return;
  panel.className = "work-log-comparison";
  if (choice.status !== "unchecked" || !choice.revision || !choice.date) {
    panel.append(el("strong", "核对当天已有日志 · 无法访问"),
      el("p", "请检查本人日志查询权限、登录和原任务授权。未查询。"));
    return;
  }
  const heading = el("strong", choice.date + " · 泰华本人日志");
  const note = el("p", "仅核对原草稿和原日期，未包含个人修改。不会填写、授权或提交。");
  const status = el("p", "本次尚未查询。");
  status.setAttribute("role", "status");
  const button = el("button", "核对当天已有日志");
  button.type = "button";
  button.className = "secondary";
  const output = el("div");
  panel.append(heading, note, status, button, output);

  const clear = () => {
    if (!panel.contains(button)) return;
    output.replaceChildren();
    status.textContent = "本次尚未查询。";
    button.disabled = false;
    button.textContent = "核对当天已有日志";
  };
  panel.disposeCheck = clear;

  function entry(label, row) {
    const card = el("article");
    const props = [row.hours == null ? "工时未指定" : row.hours + " 小时", row.project || "项目未标明"];
    card.append(el("strong", label), el("p", props.join(" · ")), el("p", row.content));
    if (row.differences?.length) card.append(el("p", row.differences.join(" · ")));
    return card;
  }

  function show(data) {
    if (data?.readOnly && data.status === "forbidden") {
      status.textContent = "当前无权核对或原任务已变化，请重新打开原任务检查权限和登录。";
      button.disabled = true;
      return;
    }
    if (!data?.readOnly || data.date !== choice.date || data.revision !== choice.revision ||
        !["partial", "similar", "other", "empty"].includes(data.status) ||
        !data.checkedAt || !Number.isFinite(Date.parse(data.checkedAt)) ||
        !Array.isArray(data.items) || data.items.length !== data.count ||
        !data.original?.content || (data.status === "empty" && data.count !== 0)) {
      status.textContent = "本次未能核实当天记录，请检查连接。不能据此判断是否已有日志。";
      return;
    }
    const time = new Date(data.checkedAt).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false});
    const similar = data.items.filter(item => item.similar).length;
    const summary = data.status === "partial" ? "未读全，仅核实 " + data.count + " 条。"
      : data.status === "empty" ? "已查完，当天没有本人日志。" : "已查完，已有 " + data.count + " 条。";
    status.textContent = summary + (similar ? "其中 " + similar + " 条内容相似，相似不代表重复。"
      : data.status === "other" ? "未发现相似项，请自行核对。" : "") + " 核对时间（北京）" + time;
    output.append(entry("原草稿", data.original));
    let index = 0;
    const more = el("button");
    more.type = "button";
    more.className = "secondary";
    function append() {
      more.remove();
      const end = Math.min(index + 8, data.items.length);
      while (index < end) {
        const row = data.items[index++];
        const match = row.sameText ? " · 正文相同" : row.similar ? " · 内容相似" : "";
        output.append(entry("已有日志 " + index + match, row));
      }
      if (index < data.items.length) {
        more.textContent = "显示更多已有日志（余 " + (data.items.length - index) + " 条）";
        output.append(more);
      }
    }
    more.addEventListener("click", append);
    append();
  }

  button.addEventListener("click", async () => {
    if (!panel.contains(button) || button.disabled) return;
    const scope = getViewScope?.()?.replace("work-log-comparison");
    const active = () => panel.contains(button) && (!scope || scope.current());
    scope?.defer(clear);
    panel.disposeCheck = () => scope ? scope.dispose() : clear();
    button.disabled = true;
    output.replaceChildren();
    status.textContent = "正在核对该日的本人日志…";
    let data;
    try {
      data = await compare(taskId, choice.revision, scope);
    } catch (error) {
      if (!active()) return;
      if ([401, 403, 404].includes(error?.status)) data = {status:"forbidden", readOnly:true};
    }
    if (!active()) return;
    button.disabled = false;
    button.textContent = "重新核对当天已有日志";
    show(data);
  });
}

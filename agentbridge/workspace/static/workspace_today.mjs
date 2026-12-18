import {isCancellation} from './workspace_lifecycle.mjs';
import {createLogReminder} from './workspace_log_reminder.mjs';
import {renderDailyWork} from './workspace_daily_work.mjs';

const clock = new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit"});
const stamp = value => {
  if (!value) return "";
  const instant = new Date(value);
  return Number.isFinite(instant.getTime()) && /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? clock.format(instant) : String(value);
};

// Only these self-service turns open the panel. Additional conditions, attachments
// or requests to edit must reach the normal composer instead.
export function dayIntent(text) {
  if (typeof text !== "string" || text.length > 80) return null;
  const q = text.normalize("NFKC").replace(/[ \t]/g, "").replace(/[。.!?]$/, "");
  if (/^(?:请)?(?:查看|打开|显示)?(?:我的)?今日(?:工作)?清单$/.test(q)) return "today";
  // Match daily_work_intent.py. Resolve relative dates against the server's Beijing day.
  const work = q.match(/^(?:请)?(?:帮我)?(?:查看|生成|打开)?(?:我的)?(今天|今日|昨天|昨日|\d{4}-\d\d-\d\d)的?(?:工作汇总|工作总结|工作日志草稿)$/)
    || q.match(/^(?:请)?(?:帮我)?(?:总结|汇总)(?:我)?(今天|今日|昨天|昨日|\d{4}-\d\d-\d\d)的?工作(?:,看看还有哪些没写进(?:工作)?日志)?$/);
  if (work) {
    const day = work[1];
    if (day.includes("-") && (!Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0,10) !== day))
      return null;
    return {work:day};
  }
  if (/^(?:请)?(?:帮我)?(?:对照|核对)(?:我)?(?:的)?今天的?(?:OA与泰华|OA和泰华)?工作日志$/i.test(q)
    || /^(?:请)?(?:帮我)?看看今天做了哪些工作,还有哪些没写进工作日志$/.test(q)) return "compare";
  return null;
}

const pendingMessages = {
  empty:"还没有查询记录，可查询 OA 待办。", running:"正在查询 OA 待办…",
  unconfirmed:"最近一次待办查询未确认成功，请检查原任务。", unavailable:"暂无可用的待办快照。需要办理时请重新查询 OA 待办。",
  limited:"最近一次仅查询了指定事项，请重新查询全部待办。", expired:"待办快照已过期，请重新查询。",
  partial:"待办未取全，仅展示已读部分。", complete:"已获取待办快照",
};
const states = {linked:"已关联", candidate:"待确认", unmatched:"未匹配"};
const sourceStatus = {complete:"已取全", partial:"未取全", unavailable:"不可用", empty:"未查询", missing:"未查询"};

export function createToday({document, $, getScope, selection, request, queryPending, openTask, openWatch}) {
  const reminder = createLogReminder({document, $, request});
  const el = (tag, cls, value = "") => {
    const e = document.createElement(tag); e.className = cls; e.textContent = value; return e;
  };
  const button = (label, cls, action) => {
    const b = el("button", cls, label); b.type = "button"; b.addEventListener("click", action); return b;
  };
  const date = $("#compare-date"), live = $("#compare-live"), work = $("#daily-work"), pending = $("#today-oa");
  const summary = $("#today-status"), groups = $("#today-groups"), sources = $("#compare-sources");
  const results = $("#compare-results"), status = $("#compare-status");
  let scope, comparing = false, querying = false, today, pendingRequest, autoTimer, followToday = true;
  let loadingBoard = false, showingWork = false;

  function renderBoard(data) {
    const {waiting, pending:oa, changes, review} = data;
    const choice = selection();
    $("#today-title").textContent = data.today + " · 今日清单";
    const host = choice?.items?.find(row => row.instance_id === choice.default_instance_id)?.display_name;
    summary.textContent = [host, "当前宿主的工作台与已配对私聊任务，含往日未结事项", "更新于 " + stamp(data.observedAt)].filter(Boolean).join(" · ");
    groups.replaceChildren();
    function section(title, kind, rows, note, more, empty, incomplete = false) {
      const box = el("section", "today-box " + kind);
      const h = el("h4", "", title); h.append(el("span", "", incomplete && !rows.length ? "—" : String(rows.length) + (more || incomplete ? "+" : "")));
      box.append(h, el("p", "today-note", note));
      const list = el("div", "today-list");
      for (const row of rows) {
        const item = button("", "today-row", () => row.watchId ? openWatch(row.watchId) : openTask(row.taskId));
        item.append(el("strong", "", row.title || "查看原任务"),
          el("span", "", [row.label, stamp(row.at)].filter(Boolean).join(" · ")));
        list.append(item);
      }
      if (!rows.length && empty) list.append(el("p", "today-empty", empty));
      if (more) list.append(el("p", "", "仅显示最近部分记录，切换页签可查看其余记录。"));
      box.append(list); groups.append(box);
    }
    let hint = pendingMessages[oa.status] || pendingMessages.unavailable;
    if (oa.observedAt) hint += " · " + stamp(oa.observedAt);
    if (oa.tracked) hint += " · " + oa.tracked + " 项已有处理记录，已从待办中移除。";
    section("需要我处理", "needs", [...waiting.items, ...oa.items], hint, waiting.hasMore,
      oa.status === "complete" ? "当前没有待处理项" : "暂无其他待处理任务", oa.status !== "complete");
    section("关注有变化", "changes", changes.items, changes.available ? "今日收到的流程变化，同一流程只列一次。" : "关注暂不可用，请核对 OA 登录和关注权限。",
      changes.hasMore, changes.available ? "今天暂无变化记录" : "", !changes.available);
    section("结果待核对", "review", review.items, "结果未知时先核对原任务，避免重复提交。", review.hasMore, "没有待核对的任务");
  }

  function renderSources(r, mode) {
    status.textContent = [mode, r.status === "complete" ? "三个来源均已取全" :
      "来源不完整，无法判断是否漏填", "未匹配不表示漏填"].join(" · ");
    for (const src of r.sources) {
      const item = el("div", "day-source " + (src.status === "complete" ? "ready" : "incomplete"));
      item.append(el("strong", "", src.label), el("span", "", (src.status !== "unavailable" && Number.isInteger(src.count) ? src.count + " 条 · " : "") +
        (sourceStatus[src.status] || "待核对")), el("p","",[stamp(src.observedAt), src.message].filter(Boolean).join(" · ")));
      sources.append(item);
    }
  }
  function renderReport(r, fresh) {
    const counts = r.counts;
    renderSources(r, fresh ? "实时查询" : "已有记录");
    if (r.originalTaskId) results.append(button("查看原日志填写卡", "secondary", () => openTask(r.originalTaskId)));
    if (!r.items.length) {
      results.append(el("p", "today-empty", r.status === "complete" ? "当日没有查到记录。" :
        fresh ? "请根据上方来源提示核对登录和权限。" : "选择日期并点击“实时对照”读取最新记录。"));
      return;
    }
    const totals = el("div","day-totals");
    for (const [key, label] of Object.entries(states)) totals.append(el("span", "", label + " " + counts[key]));
    results.append(totals);
    for (const row of r.items) {
      const block = el("article","day-record");
      const left = el("div",""), right = el("div","");
      for (const item of row.oa) left.append(el("small","", (item.collection === "done" ? "OA 已办" : "OA 已发") + " · " + stamp(item.time)),
        el("div","",item.title || "未提供标题"));
      for (const item of row.logs) right.append(el("small","", ["泰华", item.project, stamp(item.time),
        item.hours != null ? item.hours + " 小时" : ""].filter(Boolean).join(" · ")), el("div","",item.content || "未提供内容"));
      if (!row.oa.length) left.append(el("p","","没有对应的 OA 记录"));
      if (!row.logs.length) right.append(el("p","","没有对应的日志记录"));
      const verdict = el("div","day-verdict");
      verdict.append(el("strong","",states[row.state] || "待核对"), el("p","",row.reason));
      block.append(left, right, verdict); results.append(block);
    }
  }

  const controls = () => {
    work.disabled = live.disabled = comparing || !today || !date.value || date.value > today;
    pending.disabled = querying || !today;
    date.disabled = comparing || !today;
    $("#compare-today").disabled = date.disabled;
  };
  function clearReport() { sources.replaceChildren(); results.replaceChildren(); status.textContent = ""; }
  async function compare(mode) {
    if (!scope?.current() || comparing) return;
    const read = scope.replace("comparison"), day = date.value, choice = selection();
    const daily = mode === "work", fresh = daily || mode === "compare";
    showingWork = daily;
    clearReport();
    if (!day || day > today) { status.textContent = "请选择今天或更早的日期。"; controls(); return; }
    comparing = fresh; controls();
    status.textContent = fresh ? "正在读取 OA 已办、已发和泰华日志…" : "正在读取已有记录…";
    try {
      const body = {date:day, instanceId:choice.default_instance_id, expectedRevision:choice.revision};
      const report = fresh ? await request(daily ? "/api/daily-work" : "/api/daily-comparison", read, {method:"POST", csrf:true, timeoutMs:120000, body})
        : await request("/api/daily-comparison?date=" + encodeURIComponent(day), read, {timeoutMs:15000});
      read.assertCurrent();
      if (report.date !== day || report.readOnly !== true) throw new Error();
      if (daily) {
        renderSources(report, day + " 工作汇总");
        renderDailyWork({report, body, selection, date, read, results, request, el, button, openTask,
          invalidate:message => { clearReport(); status.textContent = message; comparing = false; controls(); }});
      } else renderReport(report, fresh);
    } catch (err) {
      if (read.current() && !isCancellation(err)) {
        clearReport();
        status.textContent = err.status === 409 ? "查询状态已变化，请刷新已有记录。" :
          err.status === 403 ? "无权读取本次对照，请核对账号和授权。" :
          err.status === 400 ? "请检查日期及当前宿主。" : "对照结果暂不可用，请稍后刷新已有记录。";
      }
    } finally { if (read.current()) { comparing = false; controls(); } }
  }
  async function load({intent, automatic = false, resuming = false} = {}) {
    if (!scope?.current() || (resuming && loadingBoard)) return;
    const read = scope.replace("board");
    loadingBoard = true;
    if (!automatic && !resuming) summary.textContent = "正在读取工作清单…";
    try {
      const data = await request("/api/today", read, {timeoutMs:15000});
      read.assertCurrent();
      loadingBoard = false;
      const previous = today;
      today = date.max = data.today;
      if (previous && previous !== today) {
        scope.replace("comparison").dispose();
        comparing = false;
      }
      if (intent?.work) {
        const day = intent.work;
        date.value = day.startsWith("今") ? today : day.startsWith("昨")
          ? new Date(Date.parse(today) - 86400000).toISOString().slice(0,10) : day;
        followToday = date.value === today;
      } else {
        if (intent === "compare") followToday = true;
        if (!date.value || followToday) date.value = today;
      }
      renderBoard(data); controls();
      scope.replace("expiry").timeout(() => load({automatic:true}), Math.max(1000, Math.min(60000,
        Date.parse(data.pending.expiresAt) - Date.parse(data.observedAt) + 500 || 60000)));
      // A focus event can arrive while a work query or preview is in flight.
      // Refresh the board without replacing the user's same-day selection.
      if (previous !== today || (!automatic && !(resuming && showingWork)))
        await compare(intent?.work ? "work" : intent);
    } catch (err) {
      if (read.current() && !isCancellation(err)) {
        groups.replaceChildren(); clearReport(); scope.replace("comparison").dispose();
        today = null; comparing = loadingBoard = showingWork = false; controls();
        summary.textContent = "清单暂不可用，请检查登录和权限后刷新。";
      }
    }
  }
  function schedule() {
    if (!scope?.current() || !today || autoTimer) return;
    autoTimer = scope.timeout(() => { autoTimer = null; return load({automatic:true}); }, 650);
  }
  function deactivate() {
    scope?.dispose(); scope = null; autoTimer = null; comparing = querying = loadingBoard = showingWork = false;
    reminder.deactivate();
    today = null; groups.replaceChildren(); clearReport(); controls();
  }
  async function activate(intent) {
    deactivate();
    scope = getScope().replace("today");
    // The board and explicit comparison do not depend on reminder availability.
    void reminder.activate(scope);
    await load({intent});
  }
  pending.addEventListener("click", async () => {
    if (querying || !scope?.current()) return;
    const current = scope, choice = selection();
    querying = true; controls(); summary.textContent = "正在发起只读查询…";
    try {
      pendingRequest ||= {requestKey:crypto.randomUUID(), instanceId:choice.default_instance_id, expectedRevision:choice.revision};
      const submitted = pendingRequest;
      await queryPending(submitted);
      if (pendingRequest === submitted) pendingRequest = null;
      if (current.current()) { summary.textContent = "已受理，结果将同步到清单。"; schedule(); }
    } catch (err) {
      if (current.current()) {
        if (err.status === 409 || err.status === 403 || err.status === 400) pendingRequest = null;
        summary.textContent = "查询未确认，请核对原任务后再试。";
      }
    } finally { if (current.current()) { querying = false; controls(); } }
  });
  date.addEventListener("change", () => { followToday = date.value === today; return compare(); });
  $("#compare-today").addEventListener("click", () => { followToday = true; date.value = today; return compare(); });
  live.addEventListener("click", () => compare("compare"));
  work.addEventListener("click", () => compare("work"));
  return {ready:() => Boolean(today && scope?.current()), activate, deactivate, schedule,
    resume:() => Promise.all([load({resuming:true}), reminder.refresh()]),
    refresh:() => Promise.all([load(), reminder.refresh()]), reset:() => {
    deactivate(); date.value = ""; pendingRequest = null; followToday = true;
  }};
}

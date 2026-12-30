export const statusText = {
  active: "有效", inactive: "未活动", revoked: "已撤销", expired: "已过期", quarantined: "已隔离",
  awaiting_login: "待登录", new: "未登录", succeeded: "成功", partially_succeeded: "部分成功", failed: "失败", completed: "已完成",
  validated: "已校验", queued: "等待执行", skipped: "已跳过",
  unknown: "结果未知", outcome_unknown: "结果未知", requires_user_action: "用户交互节点", waiting_user: "等待用户",
  awaiting_user: "当前等待用户", user_action_completed: "用户已处理", resumed: "已续办",
  user_action_expired: "交互已过期", user_action_rejected: "用户已拒绝", user_action_superseded: "已被替换",
  user_action_failed: "交互失败", user_action_handoff: "已转交用户",
  running: "执行中", canceled: "已取消", cancelled: "已取消", pending: "待处理", delivering: "投递中", deferred: "等待端点活动", acknowledged: "已送达",
  submitted: "已填写", approved: "已授权", rejected: "已拒绝", consumed: "已使用", superseded: "已替换",
  paused: "已暂停", available: "可用", selected: "已选择", awaiting_selection: "待选择",
  observe_only: "只读接续", resume: "恢复执行", follow_up: "后续操作", pull: "网页拉取", direct: "聊天直推",
  check_deferred: "待核验", eligible: "保活中", outside_lease: "未保活（超期）", activity_unknown: "活动未知", not_configured: "未配置",
  ready: "同步就绪", waiting_activity: "等待微信活动",
  waiting: "等待中", open: "待处理", investigating: "调查中", resolved: "已解决", suppressed: "已抑制", archived: "已归档",
  healthy: "健康", unavailable: "不可用", meeting: "达标", breached: "未达标", insufficient_data: "数据不足", observed: "仅统计",
};
export const statusClass = value => ["active", "succeeded", "approved", "submitted", "completed", "acknowledged", "eligible", "selected", "available", "healthy", "meeting", "resolved", "archived"].includes(value) ? "ok" :
  ["failed", "unknown", "outcome_unknown", "expired", "quarantined", "revoked", "rejected", "user_action_failed", "unavailable", "breached"].includes(value) ? "bad" :
  ["pending", "partially_succeeded", "delivering", "deferred", "waiting_activity", "awaiting_login", "awaiting_user", "waiting_user", "waiting", "paused", "awaiting_selection", "outside_lease", "user_action_expired", "user_action_rejected", "open", "acknowledged", "investigating"].includes(value) ? "warn" :
  ["running", "resume", "follow_up", "pull", "direct"].includes(value) ? "info" : "neutral";

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, character => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;"
  })[character]);
}
export function fmtTime(value) {
  if (!value) return "--";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? escapeHtml(value) : date.toLocaleString("zh-CN", { hour12: false });
}
export function fmtBytes(value) {
  const size = Number(value || 0);
  if (!Number.isFinite(size) || size <= 0) return "--";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}
export function fmtDuration(value) {
  const duration = Number(value || 0);
  if (!Number.isFinite(duration) || duration <= 0) return "--";
  if (duration < 1000) return `${Math.round(duration)} ms`;
  if (duration < 60000) return `${(duration / 1000).toFixed(1)} 秒`;
  return `${(duration / 60000).toFixed(1)} 分`;
}
export function fmtMetric(metric) {
  if (metric.value == null) return "--";
  if (metric.metricKey.endsWith("_rate") || metric.metricKey.endsWith("_coverage")) return `${(metric.value * 100).toFixed(1)}%`;
  if (metric.metricKey.endsWith("_ms")) return fmtDuration(metric.value);
  return Number(metric.value).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}
export function boundaryLabel(value) {
  const labels = { B0_NO_EFFECT: "B0 无副作用", B1_READ_ONLY: "B1 只读", B2_INTERACTION_CREATED: "B2 已创建交互", B3_PREPARED_AUTHORIZED: "B3 已准备/授权", B4_COMMIT_ATTEMPTED: "B4 已尝试提交", B5_VERIFIED: "B5 已权威核验" };
  return labels[value] || value || "--";
}
export function shortId(value) { return value ? `${escapeHtml(value.slice(0, 8))}…` : "--"; }
export function badge(value) { return `<span class="status ${statusClass(value)}">${escapeHtml(statusText[value] || value || "未知")}</span>`; }
export function sessionStateBadge(session) {
  if (session.state === "active" && session.session_state_basis === "check_deferred") {
    return '<span class="status warn" title="暂时无法确认登录状态">登录待核验</span>';
  }
  if (session.state === "active" && session.session_state_basis === "last_confirmed") {
    return `<span class="status warn" title="当前没有实时校验；这是最后一次确认成功时保存的状态">上次确认有效</span>`;
  }
  return badge(session.state);
}
export function empty(message) { return `<div class="empty">${escapeHtml(message)}</div>`; }
export function table(headers, rows, filterable = false) {
  if (!rows.length) return empty("暂无记录");
  return `<div class="table-shell" tabindex="0" role="region" aria-label="${escapeHtml(headers.find(Boolean) || '记录')}数据表格"><table${filterable ? " data-filter-table" : ""}><thead><tr>${headers.map(item => `<th scope="col">${escapeHtml(item)}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
}
export function messageLatencyHtml(report) {
  if (!report) return "";
  const duration = value => value === 0 ? "&lt;1 ms" : fmtDuration(value);
  const hostName = name => ({openclaw: "OpenClaw", nanobot: "NanoBot", pi: "Pi"})[name] || "--";
  const rate = (n, total) => total ? `${(100*n/total).toFixed(1)}%（${n}/${total}）` : "--";
  const rows = report.rows.map(item => {
    const host = hostName(item.host);
    const entry = item.entry === "telegram" ? "Telegram" : "Workspace";
    const stage = {reply: "提问入账至回复入账", telegram_receipt: "回复入账至 Telegram 回执",
      quick_query: "快捷待办受理至查询成功", first_card: "任务创建至首张办理卡关联",
      result_receipt: "待办结果至 Telegram 回执"}[item.stage] || "--";
    return `<tr><td>${escapeHtml(host)}</td><td>${entry}</td><td>${escapeHtml(stage)}</td>
      <td>${escapeHtml(item.sample_count)}</td><td>${escapeHtml(item.unmeasured_count)}</td>
      <td>${duration(item.p50_ms)}</td><td>${duration(item.p95_ms)}</td></tr>`;
  });
  const outcomes = (report.dispatches || []).map(d =>
    `<tr><td>${escapeHtml(hostName(d.host))}</td><td>${escapeHtml(rate(d.timeout, d.terminal))}</td>
      <td>${escapeHtml(rate(d.unknown, d.terminal))}</td></tr>`);
  return `<div class="view-head section-spaced"><div><h2>对话与投递耗时</h2>
    <p>按中央入账时间统计最近 ${escapeHtml(report.window_hours)} 小时。工作台对话请求、Telegram 历史和任务各取最近 ${escapeHtml(report.tail_limit)} 条记录。</p>
    <p>回复可能包含任务状态。快捷查询含登录等待。镜像只统计已入队的回复，所有分段收到回执才计时。首张办理卡只含填写和授权卡，记录关联时间，不代表屏幕显示时间。</p>
    <p>未计时包括等待中、查询失败和证据不足的记录。Telegram 仅按原消息配对，OpenClaw 仅统计保留原消息关联和发送回执的私聊回复。</p>
    ${Number.isSafeInteger(report.openclaw_unlinked_replies) ? `<p>OpenClaw 有 ${report.openclaw_unlinked_replies} 条回复缺少可验证的原消息标识。已单独计数，不据此判断投递失败。</p>` : ""}</div></div>
    ${table(["宿主", "提问入口", "计时区间", "样本", "未计时", "P50", "P95"], rows)}
    <div class="view-head section-spaced"><div><h2>工作台异常与恢复</h2>
      <p>分母为已结束的宿主请求。超时只按明确的错误码计数，可能同时计入接收或结果未知。</p>
      <p>“查看原任务”详情读取成功率 ${escapeHtml(rate(report.opened?.succeeded, report.opened?.attempts))}。按服务器收到的入口请求计数，不代表业务已完成。</p>
    </div></div>${table(["宿主", "超时率", "未知率"], outcomes)}`;
}
export function filterRow(searchText, status, cells) {
  return `<tr data-filter-text="${escapeHtml(String(searchText).toLowerCase())}" data-filter-status="${escapeHtml(status || "")}">${cells}</tr>`;
}
export function filteredTable(headers, rows, placeholder, statuses = []) {
  if (!rows.length) return empty("暂无记录");
  const options = statuses.map(value => `<option value="${escapeHtml(value)}">${escapeHtml(statusText[value] || value)}</option>`).join("");
  return `<section class="data-block" data-filter-scope><div class="filters"><label class="filter-field"><span>搜索</span><input type="search" data-filter-search placeholder="${escapeHtml(placeholder)}"></label>${statuses.length ? `<label class="filter-field compact"><span>状态</span><select data-filter-status><option value="">全部状态</option>${options}</select></label>` : ""}<span class="filter-count" data-filter-count>${rows.length} 条</span></div>${table(headers, rows, true)}<div class="filter-empty hidden" data-filter-empty>没有匹配记录</div></section>`;
}

export function scopeBadges(scopes) { return `<div class="scope-pills">${scopes.map(scope => `<span>${escapeHtml(scope)}</span>`).join("")}</div>`; }
export function rowMenuButton(label, items) {
  if (!items.length) return "--";
  return `<button type="button" class="row-menu-trigger" data-row-actions="${escapeHtml(JSON.stringify(items))}" aria-label="${escapeHtml(label)}操作" aria-haspopup="dialog" aria-expanded="false">操作 <span aria-hidden="true">⌄</span></button>`;
}

export function skillReviewQualityHtml(q, selectedProfiles = [], {canReview = false} = {}){
  if(!q)return '<p>历史申请未记录独立评测及版本差异。</p>';
  const report=q.evaluation;const labels={candidate:'候选版本',published:report?.baseline?.version ? `评测时线上 ${escapeHtml(report.baseline.version)}` : '历史线上对照（版本未记录）',without_skill:'不使用助手'};
  const scoped = q.publication_evidence?.schema === 'agentbridge.skill-publication-evidence.v1' && selectedProfiles.length > 0;
  const rows = scoped ? selectedProfiles.map(profile => q.publication_evidence.profiles.find(row => row.profile === profile)) : [];
  const eligible = scoped && !q.publication_evidence.shared.blocked && rows.every(row => row?.eligible && !row.blocked);
  const manual = !report || (scoped && rows.some(row => row?.source !== 'evaluation'));
  const reviewLabels = {unreviewed:'未复核',acceptable:'可接受',problem:'有问题',unknown:'未记录'};
  const hasReviewSnapshot = report && Object.hasOwn(report, 'reviews');
  const rowReview = row => {
    const saved = report.reviews?.[row.key];
    const status = saved ? (Object.hasOwn(reviewLabels, saved.status) ? saved.status : 'unknown') : hasReviewSnapshot ? 'unreviewed' : 'unknown';
    return {status, note:saved?.note || ''};
  };
  const reviewCounts = {unreviewed:0,acceptable:0,problem:0,unknown:0,skipped:0};
  for (const row of report?.rows || []) reviewCounts[row.skipped ? 'skipped' : rowReview(row).status]++;
  const skipped = reviewCounts.skipped ? `，${reviewCounts.skipped} 项已跳过` : '';
  const reviewSummary = hasReviewSnapshot
    ? `提交时人工复核：${reviewCounts.acceptable} 项可接受，${reviewCounts.problem} 项有问题，${reviewCounts.unreviewed} 项未复核${skipped}${reviewCounts.unknown ? `，${reviewCounts.unknown} 项未记录` : ''}。仅对应本次申请冻结的输出，不改变自动断言成绩。`
    : '提交时人工复核未记录；不能据此判断是否已人工检查。';
  const problems = q.candidate_problems || [];
  const problemHtml = problems.length ? `<section><h3>本次申请的候选问题（${problems.length} 项）</h3>
    <p>以下问题来自提交时冻结的人工复核，包含本次申请模式的输出及共用适用场景判断。批准前须逐项说明为何接受；可退回修改后重新评测，也可拒绝。接受理由不修改复核状态或自动断言成绩。</p>
    ${problems.map((problem, index) => {
      const row = report?.rows?.find(item => item.key === problem.row_key);
      const accepted = q.problem_resolutions?.[problem.row_key] || '';
      return `<details open><summary>问题 ${index + 1} · ${problem.kind === 'trigger' ? '共用适用场景判断' : escapeHtml(problem.profile)} · 样例 ${problem.case + 1} · 第 ${problem.repeat + 1} 次</summary>
        <p>冻结的复核说明：</p><pre class="skill-review-text">${escapeHtml(problem.note || '未填写说明')}</pre>
        ${row ? `<p>对应问题与输出：</p><pre class="skill-review-text">${escapeHtml(row.prompt || report.cases?.[problem.case]?.prompt || '')}\n${escapeHtml(row.output || row.skipped || '')}</pre>` : ''}
        ${canReview ? `<label>问题 ${index + 1} 的接受理由<textarea name="problem_resolution_${index}" maxlength="1000" placeholder="说明已核对的影响、为何本次范围内可接受；如需修复请选择退回修改。">${escapeHtml(accepted)}</textarea></label>`
          : accepted ? `<p>管理员接受理由：</p><pre class="skill-review-text">${escapeHtml(accepted)}</pre>` : '<p>尚未记录管理员接受理由。</p>'}</details>`;
    }).join('')}</section>` : '';
  return `<h3>固定修订质量依据</h3><p>${escapeHtml(q.diagnostics.message)}</p>${q.diagnostics.checks.filter(c=>c.level==='warning').map(c=>`<p>待复核：${escapeHtml(c.message)}</p>`).join('')}
    <details><summary>版本差异（${q.diff.length} 项）</summary>${q.diff.map(c=>`<p>${escapeHtml(c.field)}</p><pre class="skill-review-text">${escapeHtml(c.diff??JSON.stringify({原来:c.before,现在:c.after},null,2))}</pre>`).join('')}</details>
    <p>相对提交时的分配，本次申请新增用户 ${escapeHtml(q.audience_diff.added.join('、')||'无')}，移除用户 ${escapeHtml(q.audience_diff.removed.join('、')||'无')}。</p>
    ${(q.audience_diff.profile_changes || []).map(change=>`<p>拟调整 ${escapeHtml(change.subject)} 的模式，从 ${escapeHtml(change.before.join('、'))} 改为 ${escapeHtml(change.after.join('、'))}。</p>`).join('')}
    ${scoped?`<p><strong>${eligible?'本次申请的模式具备发布依据，仍需人工复核':'本次申请的模式存在阻断，不能批准'}</strong></p><p>${escapeHtml(q.publication_evidence.shared.reason)}</p>${rows.map((row,index)=>`<p>${escapeHtml(selectedProfiles[index])}：${escapeHtml(row?.evidence||'缺少发布依据')}</p>`).join('')}`:''}
    ${report?`${report.job_id ? `<p>提交时的评测报告：${escapeHtml(report.job_id)}</p>` : ''}${scoped?'':`<p><strong>${report.passed?'独立断言通过，语义仍需人工复核':'独立评测未通过，不能批准'}</strong></p>`}<p>${escapeHtml(report.limitations)}</p>
    ${Object.entries(report.display_scores || report.scores).map(([key, score]) => {
      const ratio = `${escapeHtml(score.passed)}/${escapeHtml(score.total)}`;
      const counts = score.skipped === undefined ? `${ratio}（历史汇总）`
        : `${score.total ? `${ratio} 通过` : '未测'} · 实测 ${escapeHtml(score.total)} · 已跳过 ${escapeHtml(score.skipped)}`;
      const original = report.scores[key];
      const prior = original && original.total !== score.total ? `（原报告汇总 ${escapeHtml(original.passed)}/${escapeHtml(original.total)}）` : '';
      return `<p>${escapeHtml(labels[key] || key)}：${counts}${prior}</p>`;
    }).join('')}
    <p>${escapeHtml(reviewSummary)}</p>
    ${report.rows.map(r=>{
      const sample = report.cases?.[r.case];
      const label = `${escapeHtml(labels[r.variant] || r.variant)} · ${escapeHtml(sample?.kind === 'trigger' ? '助手级适用判断' : sample?.profile || '未记录模式')} · ${escapeHtml(r.prompt||sample?.prompt||'模式不可用')}`;
      if (r.skipped) return `<details><summary>${label} · 已跳过</summary><p>${escapeHtml(r.skipped)}</p></details>`;
      const review = rowReview(r);
      return `<details><summary>${label} · ${r.passed?'通过':'未通过'} · 人工复核：${reviewLabels[review.status]}</summary><pre class="skill-review-text">${escapeHtml(r.output)}</pre><p>${escapeHtml(r.model||'')}</p>${review.note ? `<p>复核说明：</p><pre class="skill-review-text">${escapeHtml(review.note)}</pre>` : ''}${(r.checks||[]).map(c=>`<p>${c.passed?'✓':'×'} ${c.rule==='contains'?'应包含':c.rule==='excludes'?'不应包含':'触发判断'}：${escapeHtml(c.value||'')}</p>`).join('')}</details>`;
    }).join('')}`:''}
    ${problemHtml}
    ${manual?`<p>申请中有模式仅有人工样例。批准时须说明人工验证方法；此说明不会被标为独立评测通过。</p><label>人工验证说明<textarea name="manual_quality_reason" maxlength="1000">${escapeHtml(q.manual_quality_reason||'')}</textarea></label>`:''}`;
}

export function pendingCoverageHtml(report) {
  if (!report) return "";
  const count = key => escapeHtml(report[key]);
  const rows = report.rows.map(item => {
    const status = {candidate: "候选", unsupported: "未支持", unknown: "未判定"}[item.outcome] || "未判定";
    const cells = [item.template, item.registered_node, item.observed_node, status, item.reason, item.count];
    return `<tr>${cells.map(value => `<td>${escapeHtml(value)}</td>`).join("")}</tr>`;
  });
  return `<div class="view-head section-spaced"><div><h2>OA 待办适配情况</h2>
    <p>从最近 ${count("operation_limit")} 条操作中取近 ${count("window_hours")} 小时最多 ${count("query_limit")} 次成功查询。本次取到 ${count("query_count")} 次，其中完整 ${count("complete_count")} 次，未取全 ${count("partial_count")} 次，记录无效或超限 ${count("invalid_count")} 次。</p>
    <p>仅统计完整查询中待办出现的 ${count("observation_count")} 项次，同一待办跨查询重复计数。未支持 ${count("unsupported_count")} 项次，未判定 ${count("unknown_count")} 项次，候选 ${count("candidate_count")} 项次。</p>
    <p>实际节点未判定 ${count("unknown_node_count")} 项次。候选仅表示命中当前初筛规则，未核验权限、表单或节点。无法据此判断是否转人工。</p></div></div>
    ${table(["模板候选或类别", "登记节点或动作", "列表记录节点", "初筛结果", "原因", "出现次数"], rows)}`;
}

export function unifiedConversationHtml(report) {
  if (!report) return "";
  const ctx = report.context || {};
  const deliv = report.delivery || {};
  const claims = report.target_claims || {};
  const drops = report.lock_drops?.dropped || {};
  const clientDiag = report.client_diagnostics || {};
  const entryRows = (report.by_entry || []).map(item => [
    item.host || "--",
    item.channel || "--",
    item.turns ?? 0,
    item.answered ?? 0,
    item.stopped ?? 0,
    item.expired ?? 0,
    item.retries ?? 0,
    item.ttft_p50_ms != null ? fmtDuration(item.ttft_p50_ms) : "--",
    item.ttft_p95_ms != null ? fmtDuration(item.ttft_p95_ms) : "--",
    item.e2e_p50_ms != null ? fmtDuration(item.e2e_p50_ms) : "--",
    item.e2e_p95_ms != null ? fmtDuration(item.e2e_p95_ms) : "--",
    item.queue_p95_ms != null ? fmtDuration(item.queue_p95_ms) : "--",
  ].map(cell => `<td>${escapeHtml(cell)}</td>`).join("")).map(row => `<tr>${row}</tr>`);
  const diagSummary = Object.entries(clientDiag.by_event || {})
    .map(([ev, reasons]) => `${ev}: ${Object.entries(reasons).map(([r, c]) => `${r}=${c}`).join(", ")}`)
    .join("；") || "无";
  const outcomesSummary = Object.entries(report.outcomes || {})
    .map(([k, v]) => `${k}=${v}`).join(" · ") || "无";
  return `<div class="view-head section-spaced"><div><h2>统一会话与上下文健康</h2>
    <p>近 ${escapeHtml(report.window_hours ?? 24)} 小时总轮次 ${escapeHtml(report.total_turns ?? 0)}，全局切换 ${escapeHtml(report.switches_24h ?? 0)} 次，服务事件 ${escapeHtml(report.service_events?.total ?? 0)} 条（回执 ${escapeHtml(report.service_events?.receipts ?? 0)} 条）。</p>
    <p>上下文：摘要压缩 ${escapeHtml(ctx.compacted ?? 0)} · 超预算拒绝 ${escapeHtml(ctx.input_budget_refused ?? 0)} · 输入字节均值/P95 ${escapeHtml(ctx.input_bytes_avg ?? "--")}/${escapeHtml(ctx.input_bytes_p95 ?? "--")} · 记忆命中/跳过 ${escapeHtml(ctx.memory_hits ?? 0)}/${escapeHtml(ctx.memory_skipped ?? 0)} · 事实缺口会话 ${escapeHtml(ctx.fact_incomplete_conversations ?? 0)}。</p>
    <p>投递回执：完整 ${escapeHtml(deliv.complete ?? 0)} · 部分 ${escapeHtml(deliv.partial ?? 0)} · 失败 ${escapeHtml(deliv.failed ?? 0)} · 未知 ${escapeHtml(deliv.unknown ?? 0)} · 等待 ${escapeHtml(deliv.waiting ?? 0)}。</p>
    <p>目标占用：活跃 ${escapeHtml(claims.active ?? 0)} · 已消费 ${escapeHtml(claims.consumed ?? 0)} · 终态未释放 ${escapeHtml(claims.dead ?? 0)}。SQLite 埋点锁丢弃：${escapeHtml(drops.total ?? 0)}（action=${escapeHtml(drops.action ?? 0)} / dispatch=${escapeHtml(drops.dispatch ?? 0)}）。</p>
    <p>结果分布：${escapeHtml(outcomesSummary)}。前端脱敏诊断（共 ${escapeHtml(clientDiag.total ?? 0)} 条）：${escapeHtml(diagSummary)}。</p></div></div>
    ${table(["宿主", "入口", "总轮次", "完成", "停止", "过期", "重试", "首字 P50", "首字 P95", "端到端 P50", "端到端 P95", "排队 P95"], entryRows)}`;
}

export function taskReason(item) {
  if (item.input_expired) return "核对卡已过期，未提交";
  if (item.created_only) return "仅创建任务，未进入业务操作";
  if (item.review_category) return [item.review_category, item.review_reason].filter(Boolean).join(" · ");
  return "";
}

export function taskPageControls(page, status, scope) {
  const {matched, offset, limit, total, counts} = page;
  const states = ["outcome_unknown", "waiting_user", "active", "running", "succeeded", "partially_succeeded",
    "expired", "failed", "canceled", "superseded"];
  const reasons = {input_expired:"过期 · 核对卡未提交",created_only:"过期 · 仅创建任务",other_expired:"过期 · 其他"};
  if (page.expiry) states.splice(states.indexOf("expired")+1, 0, ...Object.keys(reasons));
  const options = states.map(key => `<option value="${key}"${key === status ? " selected" : ""}>${escapeHtml(reasons[key] || statusText[key] || key)}（${page.expiry?.[key] ?? counts[key] ?? 0}）</option>`).join("");
  const summary = matched ? `第 ${offset + 1}–${Math.min(offset + limit, matched)} 条，共 ${matched} 条` : "没有匹配任务";
  const scopeName = scope ? escapeHtml([scope.skill, scope.version, scope.profile].join(" · ")) : "全部历史任务";
  return `<div class="filters">
    <strong>${scopeName}</strong>
    ${status === "outcome_unknown" ? '<span>只读核查清单。请本人核对原任务，确认前请勿重新提交。</span>' : ""}
    ${status === "created_only" ? '<span>未发现后续操作、交互、产物或事件，无法据此判断回复是否送达。</span>' : ""}
    ${scope ? '<button class="button secondary" type="button" data-task-reset>清除助手范围</button>' : ""}
    <label class="filter-field"><span>状态</span><select data-task-status><option value="">全部状态（${total}）</option>${options}</select></label>
    <span role="status">${summary}</span>
    <button type="button" class="button secondary" data-task-offset="${Math.max(0, offset - limit)}" ${offset ? "" : "disabled"}>上一页</button>
    <button type="button" class="button secondary" data-task-offset="${offset + limit}" ${offset + limit < matched ? "" : "disabled"}>下一页</button>
  </div>`;
}

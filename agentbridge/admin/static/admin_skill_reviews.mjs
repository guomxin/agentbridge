import {empty, escapeHtml, fmtTime, table} from './admin_presentation.mjs';

export function skillAssignmentCheckHtml(check) {
  if (!check?.blocked) return "";
  const setting = value => {
    if (!value) return "未分配";
    const detail = {brief: "简要", standard: "标准", detailed: "详细"}[value.detail];
    return escapeHtml(value.profiles.join("、")) + '<br>数据源 ' + escapeHtml(value.source_id || '默认') +
      ' · ' + escapeHtml(detail || value.detail);
  };
  const rows = check.changes.map(change =>
    `<tr><td>${escapeHtml(change.subject)}</td><td>${setting(change.submitted)}</td><td>${setting(change.current)}</td></tr>`);
  return `<section><h3>分配核对未通过</h3><p class="form-error" role="alert">${escapeHtml(check.reason)}</p>
    ${rows.length ? table(["用户", "提交时分配", "当前分配"], rows) : ""}</section>`;
}

export function skillReviewChoicesHtml(check) {
  const canApprove = check?.blocked === false;
  return `<label>决定<select name="decision"><option value="changes_requested">退回修改</option>
    ${canApprove ? '<option value="approve">通过并发布</option>' : ''}<option value="rejected">拒绝</option></select></label>
    ${canApprove ? '<label class="check"><input type="checkbox" name="reviewed_tests">我已检查方法、依赖、脱敏、发布范围和全部样例结果</label>' : ''}`;
}

export function taskImpactText(tasks) {
  if (!tasks) return "任务统计不可用";
  const {total, active, waiting, expired, unsubmitted, succeeded, unknown} = tasks;
  if (waiting == null) return `关联任务 ${total} 个，进行中 ${active} 个，结果待核实 ${unknown} 个`;
  const other = total - active - expired - succeeded - unknown;
  const counts = [`关联任务 ${total} 个`, `等待用户 ${waiting} 个`, `执行中 ${active - waiting} 个`,
    `已成功 ${succeeded} 个`, `已过期 ${expired} 个`, `结果待核实 ${unknown} 个`];
  if (other > 0) counts.push(`其他已结束 ${other} 个`);
  const note = unsubmitted ? `其中 ${unsubmitted} 个任务的核对卡已过期，未提交。无需确认旧卡，实际办理结果以业务系统为准。` : "";
  return counts.join("，") + "。" + note;
}

export function renderSkillUsage(usage) {
  if (!usage?.loads) return '<p>暂无助手使用记录。</p>';
  const label = value => value === 'unknown' ? '未核实' : escapeHtml(value);
  const rows = usage.groups.map(row => {
    const time = row.mean_elapsed_ms === null ? '—' : (row.mean_elapsed_ms / 1000).toFixed(1) + ' 秒';
    const cells = [
      [row.skill_id, row.version, row.profile].map(label).join(' · '),
      [row.host, row.channel].map(label).join(' / '),
      [row.loads, row.rejected].join(' / '), [row.completed_reads ?? 0, row.empty_reads, row.partial_reads, row.page_only_reads ?? 0].join(' / '),
      row.optional_reads, [row.waiting, row.succeeded, row.expired ?? 0, row.unknown ?? 0, row.failed, row.other].join(' / '), time
    ];
    return '<tr>' + cells.map(value => '<td>' + value + '</td>').join('') + '</tr>';
  });
  return '<p>最近 ' + usage.loads + ' 条加载记录' + (usage.truncated ? '，已省略更早记录' : '') +
    '。入口按关联任务或可核实的同一回合统计。整轮读取与仅有末页的旧记录分列。一个加载可关联零个或多个任务，未记录加载的任务请在多端任务中查看。任务结束不代表已送达。</p>' +
    table(['助手 · 版本 · 模式','宿主 / 入口','加载 / 拒绝','读全 / 空 / 未读全或未核实 / 仅末页','选读文件','等待 / 成功 / 过期 / 待核实 / 失败 / 其他','平均任务时长'], rows);
}

export async function renderSkillReviewList({content, api, openReview, onError, openCompatibility}) {
  const labels={submitted:'待审批',published:'已发布',changes_requested:'需修改',rejected:'已拒绝',withdrawn:'已撤回'};
  const tones={submitted:'info',published:'ok',changes_requested:'warn',rejected:'bad',withdrawn:'neutral'};
  let state='pending', cursor=null, items=[], loading=false;
  content.innerHTML=`<div class="view-head"><p>个人发布与共享发布均须审批。请核对固定修订、使用范围及评测依据。</p></div>
    <div class="segmented" role="group" aria-label="发布申请范围">
      <button id="review-pending" type="button">待审批</button><button id="review-history" type="button">历史申请</button>
    </div>
    ${openCompatibility?'<button id="review-compatibility" class="button secondary" type="button">旧版接续审查</button>':""}
    <div id="review-rows"></div>
    <div class="review-footer"><p id="review-list-status" role="status"></p><button id="review-more" type="button" class="button secondary small" hidden>加载更多申请</button></div>
    <div id="review-metrics"></div>`;
  if(openCompatibility) content.querySelector("#review-compatibility").onclick=()=>openCompatibility().catch(onError);
  // A canceled read can finish after navigation replaced content. Keep this
  // list's nodes so cleanup cannot touch a new view or mask AbortError.
  const nodes=new Map(['pending','history','more','rows','list-status','metrics']
    .map(key=>['#review-'+key,content.querySelector('#review-'+key)]));
  const $=selector=>nodes.get(selector);
  const controls=()=>{
    for(const key of ['pending','history']) {
      $('#review-'+key).disabled=loading;
      $('#review-'+key).setAttribute('aria-pressed',String(state===key));
    }
    $('#review-more').disabled=loading;$('#review-more').hidden=!cursor;
  };
  const load=async(nextState,append=false)=>{
    if(loading)return;
    loading=true;controls();$('#review-list-status').textContent='正在加载申请。';
    try {
      const query=new URLSearchParams({state:nextState});
      if(append&&cursor)query.set('cursor',cursor);
      const result=await api('/api/skill-reviews?'+query);
      state=nextState;cursor=result.next_cursor;
      items=[...new Map([...(append?items:[]),...result.items].map(r=>[r.request_id,r])).values()];
      $('#review-rows').innerHTML=items.length?table(['申请人','助手与修订','范围','状态','提交时间','操作'],items.map(r=>`<tr><td>${escapeHtml(r.owner_subject)}</td><td>${escapeHtml(r.name||'历史助手')} / ${r.draft_revision}</td><td>${escapeHtml(r.audience.join('、'))}</td><td><span class="status ${tones[r.state]||'neutral'}">${escapeHtml(labels[r.state]||r.state)}</span></td><td>${fmtTime(r.created_at)}</td><td><button class="button secondary small" data-skill-review="${escapeHtml(r.request_id)}">查看申请</button></td></tr>`)):empty('暂无申请。');
      $('#review-rows').querySelectorAll('[data-skill-review]').forEach(b=>b.onclick=()=>openReview(b.dataset.skillReview).catch(onError));
      $('#review-list-status').textContent=`已显示 ${items.length} 项申请。`;
      if(result.metrics) {
        const ratings={useful:'有帮助',incorrect:'结果有误',not_applicable:'不适用'};
        const states = {queued:"待提炼", processed:"已处理", skipped:"已跳过", failed:"失败"};
        const captures = (result.metrics.captures || []).map(row =>
          `<p>自动提炼 · ${row.source === "shared" ? "统一会话" : "原时间线"} · ${states[row.state] || "其他"}
            ${Number(row.count)} 条，其中保留回答正文 ${Number(row.with_text)} 条</p>`).join("");
        $('#review-metrics').innerHTML=`<details><summary>版本反馈与后台任务</summary><p>用户反馈不等于独立成功率，加载数量不作为质量证明。</p>${captures}${renderSkillUsage(result.metrics.usage)}${result.metrics.feedback.map(r=>`<p>${escapeHtml(r.skill_id)} · ${escapeHtml(r.version)} · ${escapeHtml(r.profile||'模式未记录')} · ${ratings[r.rating]} ${r.count} 次</p>`).join('')||'<p>暂无版本反馈。</p>'}${result.metrics.jobs.map(r=>`<p>${r.kind==='evaluation'?'评测':'生成'} · ${escapeHtml(r.state)} ${r.count} 项</p>`).join('')}</details>`;
      }
    } catch(e) {
      if(e.name!=='AbortError')$('#review-list-status').textContent=e.message;
      throw e;
    } finally {loading=false;controls();}
  };
  for(const key of ['pending','history'])$('#review-'+key).onclick=()=>load(key).catch(onError);
  $('#review-more').onclick=()=>load(state,true).catch(onError);
  await load('pending');
}

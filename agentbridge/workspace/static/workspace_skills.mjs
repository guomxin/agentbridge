import { personalCommand } from "./workspace_personal_methods.mjs";
import { issuePanel } from "./workspace_skill_issues.mjs";
import { isCancellation } from "./workspace_lifecycle.mjs";
import { createSkillLeaveGuard } from "./workspace_skill_leave.mjs";
import { skillReportHtml, skillProgressHtml, skillOriginHtml, comparisonText, skillReviewSummary } from "./workspace_skill_report.mjs";
import { createSkillConfigurationEditor, configurationProposal } from "./workspace_skill_editor.mjs";

const profileLabels = {preview: "草稿预览", fill: "准备填单", review: "总结与复核", track: "进展追踪", search: "案例检索", single: "单项办理", batch: "批量办理", use: "使用"};
export function profileLabel(profile, mode) {
  if (mode === "text" && ["fill", "single", "batch"].includes(profile)) return "文字处理 · " + profile;
  return Object.hasOwn(profileLabels, profile) ? profileLabels[profile] : profile;
}

async function readDraftImport(file) {
  if (file.size > 1024 * 1024) throw new Error('文件不能超过 1 MiB。');
  const value = JSON.parse(await file.text());
  if (value?.format === 'agentskills.files.v1') {
    if (file.size > 384 * 1024) throw new Error('标准文件包不能超过 384 KiB。');
    return value;
  }
  if (value?.format !== 'agentbridge.skill-draft.v1' || !value.proposal ||
      typeof value.proposal !== 'object' || Array.isArray(value.proposal)) throw new Error('不支持的草稿格式');
  // Only the proposal is saved, under a fresh identity. Source claims grant
  // no authority. The central validator still enforces decoded content limits.
  if (new Blob([JSON.stringify(value.proposal)]).size > 512 * 1024) throw new Error('草稿内容不能超过 512 KiB。');
  if (value.source?.standard_name !== undefined) {
    const name = value.source.standard_name;
    if (typeof name !== 'string' || name.length > 64 || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name)) throw new Error('标准名称格式无效。');
    value.proposal = {...value.proposal, standard_metadata: {...value.proposal.standard_metadata, name}};
  }
  return value;
}

export function skillCatalogModes(profiles) {
  return Object.entries(profiles).map(([id, state]) => {
    const missing = state.missing || [];
    const usable = !missing.length && Boolean(state.available || state.needs_source);
    const note = missing.length ? `当前不可用（${missing.join('；')}）` : state.needs_source ? '使用时需选择数据源' : usable ? '' : '当前不可用';
    return {id, usable, text: [profileLabel(id, state.conversation_mode), state.description, note].filter(Boolean).join(' · '),
      show: Boolean(state.description || note)};
  });
}

export function skillPublicationCoverage(draft, report, evidence) {
  if (evidence !== undefined) {
    const current = evidence?.schema === "agentbridge.skill-publication-evidence.v1" &&
      evidence.revision === draft.revision && evidence.content_hash === draft.bundle.content_hash;
    return Object.keys(draft.bundle.manifest.profiles).map(profile => {
      const row = current && evidence.profiles?.find(item => item.profile === profile);
      return {profile, eligible: Boolean(row?.eligible && !row.blocked && !evidence.shared?.blocked),
        evidence: row?.evidence || "发布依据已变化，请刷新草稿。"};
    });
  }
  const samples = new Set(Array.isArray(draft.tested_profiles) ? draft.tested_profiles
    : (draft.tests || []).filter(t => t.revision === draft.revision && t.status === "reported").map(t => t.profile));
  const evaluated = new Set(report?.passed && report.revision === draft.revision && report.content_hash === draft.bundle.content_hash
    ? (report.cases || []).filter(c => c.kind === "output").map(c => c.profile) : []);
  return Object.keys(draft.bundle.manifest.profiles).map(profile => ({profile,
    eligible: samples.has(profile) || evaluated.has(profile),
    evidence: evaluated.has(profile) ? "本修订输出断言通过，语义待人工复核" : samples.has(profile) ? "本修订已有样例，待人工复核" : "本修订尚无输出样例",
  }));
}

function proposalFromBundle(bundle) {
  return {...Object.fromEntries(["name", "description", "selection", "profiles", "executionMode", "required_resources"].map(k => [k, bundle.manifest[k]])),
    ...(bundle.manifest.standard_metadata ? {standard_metadata: bundle.manifest.standard_metadata} : {}),
    instructions: bundle.resources["SKILL.md"], references: Object.fromEntries(Object.entries(bundle.resources).filter(([k]) => k !== "SKILL.md"))};
}

// Offer the exact displayed text. A selected line never replaces metadata or a dependency.
function candidateAdditions(bundle, candidate) {
  const original = bundle.resources["SKILL.md"];
  const seen = new Set([...original.split(/\r?\n/), ...original.split(/\n\s*\n/)].map(s => s.trim()));
  const rows = [];
  function add(label, text) {
    const value = text.trim();
    if (!value || seen.has(value) || seen.has("- " + value)) return;
    seen.add(value);
    rows.push({label, value});
  }
  for (const paragraph of candidate.instructions.split(/\n\s*\n/)) {
    // Keep indented blocks and Markdown lists intact when a paragraph is structured.
    add("规则", paragraph);
  }
  for (const [key, label] of [["inputs","输入"], ["steps","步骤"], ["exceptions","例外"], ["acceptance","验收条件"]]) {
    for (const value of candidate.method?.[key] || []) add(label, value);
  }
  return rows;
}

function appendToProposal(bundle, selected) {
  const proposal = proposalFromBundle(bundle);
  const additions = selected.map(({label,value}) => "## 补充" + label + "\n" + value).join("\n\n");
  proposal.instructions += "\n\n" + additions;
  return proposal;
}

function ordered(value) {
  if (Array.isArray(value)) return value.map(ordered);
  if (value && typeof value === "object") return Object.fromEntries(Object.keys(value).sort().map(k => [k, ordered(value[k])]));
  return value;
}

function comparableDependencies(value) {
  if (value === undefined) return value;
  const normalized = {...value, all: [...(value.all || [])].sort(), any: [...(value.any || [])].sort()};
  // An explicit database requirement, even {}, is different from no database
  // requirement. Only its all/any defaults and order are presentation noise.
  if (Object.hasOwn(value, "database")) normalized.database = comparableDependencies(value.database);
  return normalized;
}

export function skillCandidateDiff(bundle, candidate) {
  const before = proposalFromBundle(bundle);
  const after = {...candidate, profiles: candidate.profiles || {use: {}}, references: candidate.references || {}, executionMode: candidate.executionMode || "read_exploration"};
  after.required_resources ??= Object.fromEntries(Object.keys(after.profiles).map(p => [p, Object.keys(after.references)]));
  if (candidate.method) {
    after.instructions += "\n\n" + [["输入", "inputs"], ["步骤", "steps"], ["异常处理", "exceptions"], ["验收", "acceptance"]]
      .filter(([, key]) => candidate.method[key]?.length)
      .map(([title, key]) => `## ${title}\n${candidate.method[key].map((v, i) => `${i + 1}. ${v}`).join("\n")}`).join("\n\n");
  }
  after.instructions = after.instructions.trim();
  const changes = [];
  const compare = (label, a, b, normalize = v => v) => {
    if (JSON.stringify(ordered(normalize(a))) !== JSON.stringify(ordered(normalize(b)))) changes.push({label, before: a, after: b,
      kind: a === undefined ? "新增" : b === undefined ? "移除" : "修改"});
  };
  for (const [key, label] of [["name", "名称"], ["description", "简介"], ["instructions", "处理方法"], ["selection", "适用范围与输出"], ["executionMode", "执行方式"], ["standard_metadata", "来源声明"]]) compare(label, before[key], after[key]);
  for (const [key, label] of [["profiles", "模式与能力依赖"], ["references", "参考资料"], ["required_resources", "模式必读资料"]]) {
    for (const name of [...new Set([...Object.keys(before[key] || {}), ...Object.keys(after[key] || {})])].sort()) compare(`${label} · ${name}`, before[key]?.[name], after[key]?.[name], key === "profiles" ? comparableDependencies : undefined);
  }
  return changes;
}

export function skillCandidateRemovals(changes) {
  const removed = [];
  for (const change of changes) {
    const [kind, name] = change.label.split(" · ");
    if (kind === "模式与能力依赖") {
      if (change.after === undefined) removed.push(`模式：${profileLabel(name)}（${name}）`);
      else {
        for (const key of ["all", "any"]) {
          const missing = (change.before?.[key] || []).filter(item => !(change.after[key] || []).includes(item));
          if (missing.length) removed.push(`${name} ${key === "all" ? "必需" : "任选"}能力：${missing.join("、")}`);
        }
        if (change.before && Object.hasOwn(change.before, "database") && !Object.hasOwn(change.after, "database")) removed.push(`${name} 数据源要求`);
        else for (const key of ["all", "any"]) {
          const missing = (change.before?.database?.[key] || []).filter(item => !(change.after.database?.[key] || []).includes(item));
          if (missing.length) removed.push(`${name} 数据源${key === "all" ? "必需" : "任选"}能力：${missing.join("、")}`);
        }
      }
    } else if (kind === "参考资料" && change.after === undefined) removed.push(`参考资料：${name}`);
    else if (kind === "模式必读资料") {
      const missing = (change.before || []).filter(item => !(change.after || []).includes(item));
      if (missing.length) removed.push(`${name} 必读资料：${missing.join("、")}`);
    }
  }
  return removed;
}

export function createSkillForms({ document, state, $, api: request, startTrial, showManager, getScope, FormData: FormDataType = globalThis.FormData, eventTarget = globalThis, confirm }) {
  const leaveGuard = createSkillLeaveGuard({document, eventTarget, confirm});
  let updateGeneration = null, updateEvaluation = null, draftListPage = null, checkTurns = null;
  let jobPage = {params:{}, prior:[]}, rememberCandidate = null;
  const candidateChecks = new Map();
  const adoptionsByView = new WeakMap();
  const pendingAdoptions = view => {
    if (!adoptionsByView.has(view)) adoptionsByView.set(view, new Set());
    return adoptionsByView.get(view);
  };
  function refreshAdoptionButtons(view) {
    if (!view.current()) return;
    const pending = pendingAdoptions(view);
    $('#skill-jobs')?.querySelectorAll('[data-adopt-job]').forEach(b => { b.disabled = pending.has(b.dataset.adoptJob); });
    const jobId = $('#skill-candidate-preview')?.dataset.adoptJob;
    for (const id of ['candidate-save-new', 'candidate-replace', 'candidate-refresh', 'candidate-append']) {
      const button = $('#' + id);
      if (button) button.disabled = pending.has(jobId);
    }
  }
  const scopedApi = scope => (path, options = {}) => request(path, { ...options, scope });
  const modelHost = () => {
    const hosts = state.hostChoices;
    if (!hosts) return null;
    const instanceId = hosts.default_instance_id;
    if (!instanceId || hosts.default_unavailable) return null;
    return {instanceId, expectedRevision:hosts.revision};
  };
  const modelHint = () => {
    const id = modelHost()?.instanceId;
    const host = state.hostChoices?.items?.find(item => item.instance_id === id);
    return id ? "执行宿主 · " + escapeHtml(host?.display_name || id) : "请先选择可用宿主。";
  };
  const draftActions = scope => (action, data = {}) => {
    const hostSelection = ["generate","evaluate"].includes(action) ? modelHost() : null;
    if (["generate","evaluate"].includes(action) && !hostSelection && (state.hostChoices || state.webPage))
      throw new Error("请先选择当前页面的执行宿主。");
    return request("/api/skill-drafts", {
      method:"POST", csrf:true, body:{action, data, ...(hostSelection ? {hostSelection} : {})}, scope,
    });
  };
  async function navigateAfterAction(scope, action) {
    if (!await leaveGuard.request() || !scope.current()) return false;
    const permit = leaveGuard.capture();
    const finish = leaveGuard.begin(scope);
    if (!finish) return false;
    try { return await action(permit); } finally { finish(); }
  }
  async function reloadDraft(id, permit, evaluation) {
    const view = getScope();
    if (await loadSkillDrafts(permit) === false) return false;
    if (id && view.current()) await showSkillDraft(id, permit, evaluation);
  }
  function downloadJson(value, filename, scope) {
    scope.assertCurrent();
    const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
    const release = scope.defer(() => URL.revokeObjectURL(url));
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.click();
    scope.timeout(() => { URL.revokeObjectURL(url); release(); }, 1000);
  }
  const draftStatus={submitted:"待审批",published:"已发布",changes_requested:"需修改",rejected:"已拒绝",withdrawn:"已撤回",editing:"草稿",archived:"已归档"};
  function renderDraftList(items, archived = false) {
    const list=$("#draft-list");list.replaceChildren();
    if(!items.length)list.textContent=archived?"暂无已归档草稿。":"还没有草稿。可描述需求或选择对话回合来创建。";
    for(const d of items){const b=document.createElement("button");b.className="secondary";b.textContent=`${d.name} · 修订 ${d.revision} · ${draftStatus[d.review_state||d.state]||d.state}${d.published_version?" · 线上 "+d.published_version:" · 尚未发布"}`;b.onclick=()=>showSkillDraft(d.draft_id);list.append(b);}
  }
  async function loadSkillDrafts(permit, archivedJobs = 0) {
    const parent = getScope();
    if (!await leaveGuard.request(permit) || !parent.current()) return false;
    const scope = parent.replace("skill-draft-list");
    parent.replace("skill-workbench-home").dispose();
    parent.replace("skill-draft-detail").dispose();
    parent.replace("skill-jobs-request").dispose();
    parent.replace("skill-candidate-preview").dispose();
    rememberCandidate = null;
    candidateChecks.clear();
    const api = scopedApi(scope);
    const draftAction = draftActions(scope);
    const root=$("#skill-authoring"); if (!root) return;
    root.innerHTML = '<p role="status">正在加载草稿。</p>';
    try {
      const data=await api("/api/skill-drafts?state=active");scope.assertCurrent();
      root.innerHTML=`<section class="draft-library"><header class="draft-library-heading skill-create"><div><h3>创建私有草稿</h3><p>从需求或选定对话保存方法。草稿仅自己可见。纯文字方法可在工作台个人启用，调用业务工具或分享给他人须经审批。</p></div>
        <div class="draft-actions"><button id="draft-generate" class="primary">描述需求生成</button><button id="draft-extract" class="secondary">从对话保存方法</button><button id="draft-import" class="secondary">导入草稿</button></div></header>
        <label class="draft-auto skill-create"><input type="checkbox" id="draft-auto" ${data.preferences.value.auto_draft?"checked":""}> 自动沉淀有价值的交互（仅私有草稿，不自动发布）</label>
        <div id="skill-workbench-home"></div><p id="draft-error" role="status"></p><div id="skill-candidate-preview"></div>
        <div class="skill-manage" id="skill-member-issues"></div>
        <div class="skill-manage"><h3>我的草稿</h3><div class="draft-actions"><button id="draft-active" type="button" class="secondary" aria-pressed="true">活动草稿</button><button id="draft-archived" type="button" class="secondary" aria-pressed="false">已归档</button></div>
        <div id="draft-list"></div><button id="draft-more" class="secondary" type="button" hidden>加载更多草稿</button><p id="draft-page-status" role="status"></p></div>
        </section><div id="draft-detail" class="skill-manage"></div>`;
      $("#draft-generate").onclick=()=>{$("#skill-generate-form").hidden=false;$("#skill-generate-material").focus();};
      renderSkillWorkbenchHome(data);
      if (archivedJobs > 0) {
        $("#skill-background-jobs").open = true;
        $("#draft-error").textContent = `归档时仍有 ${archivedJobs} 个排队或运行中的任务。归档不会取消任务，可在“后台生成与评测”中查看或取消。`;
      }
      issuePanel({document, root:$('#skill-member-issues'), api:request, scope});
      $("#draft-auto").onchange=async e=>{try { const result = await navigateAfterAction(scope, async permit => {await draftAction("preferences",{value:{auto_draft:e.target.checked},expected_revision:data.preferences.revision}); await loadSkillDrafts(permit);}); if (result === false) e.target.checked=!e.target.checked; } catch(err){if(!scope.current()||isCancellation(err))return;$("#draft-error").textContent=err.message;e.target.checked=!e.target.checked;} };
      $("#draft-import").onclick=()=>{
        const input=document.createElement("input");input.type="file";input.accept="application/json,.json";
        input.onchange=async()=>{
          try {
            const file=input.files[0];if(!file)return;
            const value=await readDraftImport(file);scope.assertCurrent();
            await navigateAfterAction(scope, async permit => {
              if(value.format==="agentskills.files.v1")await draftAction("import_standard",{package:value,request_key:crypto.randomUUID()});
              else if(value.format==="agentbridge.skill-draft.v1")await draftAction("save",{proposal:value.proposal,request_key:crypto.randomUUID(),provenance:{kind:"import"}});
              else throw new Error("不支持的草稿格式");
              await loadSkillDrafts(permit);
              if (parent.current()) showManager?.();
            });
          } catch(err){if(scope.current()&&!isCancellation(err))$("#draft-error").textContent=err.message;}
        };input.click();
      };
      renderDraftList(data.items);
      let listState = 'active', items = data.items, cursor = data.next_cursor, loading = false;
      const pageControls = () => {
        $('#draft-active').setAttribute('aria-pressed', String(listState === 'active'));
        $('#draft-archived').setAttribute('aria-pressed', String(listState === 'archived'));
        for (const id of ['draft-active','draft-archived','draft-more']) $('#'+id).disabled = loading;
        $('#draft-more').hidden = !cursor;
      };
      const page = async (nextState, append = false) => {
        if (loading || !scope.current()) return;
        if (!append && !await leaveGuard.request()) return;
        const permit = append ? null : leaveGuard.capture();
        const requestScope = scope.replace('draft-page');
        loading = true; pageControls(); $('#draft-page-status').textContent = '正在加载草稿。';
        try {
          const params = new URLSearchParams({state:nextState});
          if (append && cursor) params.set('cursor',cursor);
          const result = await scopedApi(requestScope)('/api/skill-drafts?'+params);
          requestScope.assertCurrent();
          if (!append) {
            if (!await leaveGuard.request(permit)) { $('#draft-page-status').textContent='草稿有新修改，列表未切换。'; return; }
            parent.replace('skill-draft-detail').dispose(); $('#draft-detail').replaceChildren();
          }
          listState = nextState;
          items = [...new Map([...(append ? items : []), ...result.items].map(d=>[d.draft_id,d])).values()];
          cursor = result.next_cursor;
          renderDraftList(items, listState === 'archived');
          $('#draft-page-status').textContent = `已显示 ${items.length} 份草稿。`;
        } catch(e) { if(requestScope.current()&&!isCancellation(e)) $('#draft-page-status').textContent = e.message; }
        finally { if(scope.current()) {loading=false;pageControls();} }
      };
      $('#draft-active').onclick = () => page('active');
      $('#draft-archived').onclick = () => page('archived');
      $('#draft-more').onclick = () => page(listState,true);
      const listPage = {state:()=>listState, update:(result, expectedState)=>{
        if(loading||listState!==expectedState)return;
        items=result.items;cursor=result.next_cursor;renderDraftList(items,listState==='archived');pageControls();
      }};
      draftListPage=listPage;
      scope.defer(()=>{if(draftListPage===listPage)draftListPage=null;});
      pageControls();
    } catch(e){if(!scope.current()||isCancellation(e))return false;root.textContent=e.message;return false;}
  }
  const publicationLabel = row => row?.published?.length ? " · 已发布 " + escapeHtml(row.published.join("、")) : "";
  async function showSkillDraft(id, permit, carriedEvaluation = null) {
    const view = getScope();
    if (!await leaveGuard.request(permit) || !view.current()) return false;
    showManager?.();
    const scope = view.replace("skill-draft-detail");
    const api = scopedApi(scope);
    const draftAction = draftActions(scope);
    const root=$("#draft-detail");
    root.innerHTML = '<p role="status">正在加载草稿详情。</p>';
    try {
      const d=await api("/api/skill-drafts?id="+encodeURIComponent(id));scope.assertCurrent();const m=d.bundle.manifest;
      root.innerHTML=`<form id="draft-editor" class="draft-editor"><h3>${escapeHtml(m.name)}</h3><p id="draft-revision-label">已保存：修订 ${d.revision} · 来源：${escapeHtml(d.provenance.kind)} · 仅保存方法，勿包含业务原文或凭据。</p>${d.provenance.conversation ? `<details><summary>来源对话 · ${escapeHtml(d.provenance.conversation.instance_id)} · ${d.provenance.conversation.turns.length} 轮</summary><ul>${d.provenance.conversation.turns.map(t=>`<li>${escapeHtml(new Date(t.created_at).toLocaleString())} · ${escapeHtml(t.instance_id || t.dispatch_id)}</li>`).join('')}</ul></details>` : ''}<p id="draft-save-state" role="status"></p><fieldset id="draft-editor-fields"><legend>编辑草稿</legend>
        <label>名称<input name="name" required maxlength="120" value="${escapeHtml(m.name)}"></label>
        <label>简介<textarea name="description" required maxlength="500">${escapeHtml(m.description)}</textarea></label>
        <label>处理方法<textarea name="instructions" required maxlength="80000" rows="12">${escapeHtml(d.bundle.resources["SKILL.md"])}</textarea></label>
        <details class="skill-config"><summary>高级设置 · 适用场景、模式、执行范围与参考资料</summary>
        ${[["use_when","适用场景"],["not_for","不适用场景"],["output","输出结果"]].map(([k,t])=>`<label>${t}<textarea name="${k}" required maxlength="500">${escapeHtml(m.selection[k])}</textarea></label>`).join("")}
        <div id="skill-configuration"></div></details>
        <div id="skill-conversation-modes" class="skill-config"></div>
        <label>试用或启用模式<select id="draft-test-profile">${Object.keys(m.profiles).map(p => `<option value="${escapeHtml(p)}">${escapeHtml(profileLabel(p, d.personal_method?.eligible ? "text" : null))}（${escapeHtml(p)}）</option>`).join("")}</select></label>
        <div class="draft-actions"><button type="submit">保存新修订</button><button type="button" id="draft-test" class="secondary">试用已保存修订 ${d.revision}</button><button type="button" id="draft-export" class="secondary">导出</button><button type="button" id="draft-archive" class="secondary">归档</button></div></fieldset><p id="draft-detail-error" role="alert" aria-live="assertive"></p></form>
        ${d.personal_method ? `<section class="draft-editor"><h4>个人方法 · 仅限本人</h4>
          <p id="personal-state" role="status"></p>
          <div class="draft-actions"><button type="button" id="draft-personal-enable" class="primary">启用个人方法</button>
            <button type="button" id="draft-personal-disable" class="secondary">停用个人方法</button></div></section>` : ""}
        <div class="draft-actions"><label>按修订号查找<input id="draft-revision-search" type="number" min="1" max="500" placeholder="全部"></label>
        <button type="button" class="secondary" id="draft-revision-find">查找修订</button>
        <label>历史修订<select id="draft-revision">${d.revisions.map(v=>`<option value="${v.revision}">修订 ${v.revision}${publicationLabel(v)}</option>`).join("")}</select></label><button type="button" id="draft-revision-more" class="secondary" ${d.revisions.length < d.revision ? "" : "hidden"}>更早修订</button>
        <button type="button" id="draft-restore" class="secondary">查看恢复差异</button></div>
        <div id="draft-restore-preview" aria-live="polite"></div><p>恢复会创建新草稿。线上版本保持不变，重新试用并通过审批后才会生效。</p>
        <h4>样例试运行</h4><p>以下为模型样例，未经独立验证，需人工核对。</p>
        <div id="skill-sample-list">${d.tests.map(t=>`<details><summary>修订 ${t.revision} · ${escapeHtml(profileLabel(t.profile))}（${escapeHtml(t.profile)}） · ${escapeHtml({reported:'已保存，待复核',running:'试用中'}[t.status] || t.status)}</summary><pre>${escapeHtml(t.prompt)}\n${escapeHtml(t.output||"等待样例结果")}</pre>${t.status === 'reported' && t.test_id ? `<button type="button" class="secondary" data-sample-case="${escapeHtml(t.test_id)}">转成验收样例</button><form data-sample-feedback="${escapeHtml(t.test_id)}" class="draft-editor"><label>这个样例是否有帮助？<select name="rating"><option value="useful">有帮助</option><option value="incorrect">结果有误</option></select></label><label>一句话说明<textarea name="comment" required maxlength="1000" placeholder="例如：把计划误写成已完成。"></textarea></label><button type="submit" class="secondary">保存反馈</button><p role="status"></p></form>` : ''}</details>`).join("")||"暂无样例"}</div>
        <details ${d.personal_method?.eligible ? "" : "open"}><summary>正式发布 · 评测、业务依赖与共享审批</summary>
        <div id="skill-quality-panel"></div><form id="draft-submit" class="draft-editor"><h4 id="draft-publication-title">申请发布已保存修订 ${d.revision}</h4><fieldset id="skill-publication-profiles"><legend>本次发布模式</legend><p>正在核对本修订样例。</p></fieldset><p id="skill-publication-state" role="status"></p><fieldset id="skill-recipients"><legend>使用范围</legend></fieldset><label>发布说明<textarea name="reason" required maxlength="1000"></textarea></label><section id="draft-release-preview" aria-live="polite"></section><button id="draft-submit-button" type="submit" disabled>预览使用范围与选择影响</button></form>
        <h4>发布申请</h4><div id="draft-requests"></div></details>`;
      const error=e=>{if (scope.current() && !isCancellation(e)) {
        const notice=$("#draft-detail-error");notice.textContent=e.message;
        notice.scrollIntoView?.({block:"nearest",behavior:"smooth"});
      }};
      const editor = $("#draft-editor");
      editor.addEventListener("invalid", event => {
        const details = event.target.closest("details");
        if (details) details.open = true;
      }, true);
      const modeSelect = $("#draft-test-profile");
      if (d.personal_method?.enabled) modeSelect.value = d.personal_method.profile;
      const fields = ["name", "description", "instructions", "use_when", "not_for", "output"];
      const configuration = createSkillConfigurationEditor({document,root:$("#skill-configuration"),bundle:d.bundle,
        catalog:d.authoring_catalog || {},onChange:()=>refreshState()});
      const readFields = () => ({...Object.fromEntries(fields.map(k => [k, editor.elements?.namedItem(k)?.value ?? ""])),configuration:configuration.read()});
      let savedFields = readFields();
      let retainedEvaluation = carriedEvaluation;
      let readEvaluation = () => retainedEvaluation?.value || {cases: [], repeats: '1'};
      let reviewForms = [];
      const reviewValue = form => JSON.stringify({status:form.querySelector('[name=review_status]').value,note:form.querySelector('[name=review_note]').value});
      const reviewDirty = () => reviewForms.some(form => reviewValue(form) !== form.dataset.savedReview);
      let savedEvaluation = carriedEvaluation?.baseline ?? JSON.stringify(readEvaluation());
      const evaluationDirty = () => JSON.stringify(readEvaluation()) !== savedEvaluation;
      const editorSnapshot = () => JSON.stringify({method: readFields(), evaluation: readEvaluation(), reviews: reviewForms.map(reviewValue)});
      let busy = false;
      let initialReady = false, initialLoading = false;
      const initialNotice = "正在加载草稿检查，请稍候。";
      let coverage = null, displayedReportId = null;
      const isDirty = () => JSON.stringify(readFields()) !== JSON.stringify(savedFields);
      const refreshState = () => {
        if (!scope.current()) return;
        const dirty = isDirty();
        const processing = busy || leaveGuard.busy();
        const blocked = processing || !initialReady;
        leaveGuard.update();
        $("#draft-revision-label").textContent = `已保存：修订 ${d.revision} · 来源：${d.provenance.kind} · 仅保存方法，勿包含业务原文或凭据。`;
        $("#draft-publication-title").textContent = `申请发布已保存修订 ${d.revision}`;
        $("#draft-save-state").textContent = `已保存修订 ${d.revision} · ${!initialReady ? initialLoading ? "正在加载草稿检查" : "草稿检查尚未加载，请重试" : processing ? "正在处理，请稍候" : dirty ? "有未保存修改。请先保存，再评测或申请发布。" : "当前内容已保存"}`;
        $("#draft-editor-fields").disabled = blocked;
        for (const form of reviewForms) for (const input of form.querySelectorAll("input,textarea,select,button")) input.disabled = processing;
        for (const control of editor.querySelectorAll("input,textarea,select,button")) control.disabled = blocked || (d.state === "archived" && control.id !== "draft-export");
        configuration.setDisabled(blocked || d.state === "archived");
        $("#draft-test").textContent = dirty ? "保存后试用" : `试用已保存修订 ${d.revision}`;
        $("#draft-archive").disabled = blocked || d.state === "archived";
        for (const id of ["draft-restore", "draft-revision", "draft-revision-find", "draft-revision-more", "draft-revision-search", "skill-recipients", "skill-publication-profiles"]) $("#"+id).disabled = blocked;
        if (d.personal_method) {
          const method = d.personal_method;
          const eligible = method.eligible && method.revision === d.revision;
          const enable = $("#draft-personal-enable"), disable = $("#draft-personal-disable");
          enable.hidden = !eligible || (method.enabled && method.profile === modeSelect.value);
          disable.hidden = !eligible || !method.enabled;
          enable.disabled = blocked || dirty || !eligible;
          disable.disabled = blocked || !eligible || !method.enabled;
          enable.textContent = method.enabled ? "更新个人模式" : "启用个人方法";
          $("#personal-state").textContent = d.state === "archived" ? "已归档，个人方法已停用。" :
            method.revision !== d.revision ? "修订已变更，需刷新后重新启用。" :
            !eligible ? "含业务依赖或执行能力，不能直接启用。请完成下方正式发布审批。" :
            (method.enabled ? "已启用修订 " + d.revision + " · " + profileLabel(method.profile, "text") + "。可前往「使用助手」处理文字。"
              : "可启用已保存的修订，在工作台单独处理文字。") +
            "仅本人可用，不调用业务工具。保存新修订或归档即停用。共享与业务操作须另行审批。";
        }
        const selected = [...$("#skill-publication-profiles").querySelectorAll('input[name="profiles"]:checked')].map(input => input.value);
        $("#draft-submit-button").disabled = dirty || blocked || !coverage || !selected.length || d.state === "archived";
        $("#skill-publication-state").textContent = dirty ? "有未保存修改，不能申请发布旧内容。" :
          !coverage ? "正在核对本修订样例。" : !selected.length ? "请选择已有本修订输出样例的模式；样例仍需人工复核。" :
          `将申请：修订 ${d.revision} · ${selected.map(profileLabel).join("、")}。不会增加业务权限。`;
        const evaluate = $("#skill-eval-submit");
        if (evaluate) evaluate.disabled = dirty || blocked || d.state === "archived";
        const saveCases = $("#skill-save-pending");
        if(saveCases) saveCases.disabled = dirty || blocked || d.state === "archived";
      };
      leaveGuard.register(scope, {isDirty: () => isDirty() || evaluationDirty() || reviewDirty(), isBusy: () => busy, snapshot: editorSnapshot, refresh: refreshState,
        notify: message => error(new Error(message))});
      const requireSaved = ({clearingRegression = false} = {}) => {
        scope.assertCurrent();
        if (!initialReady) throw new Error(initialNotice);
        if (reviewDirty()) throw new Error("有未保存的复核说明，请先保存复核。");
        if (busy || leaveGuard.busy()) throw new Error("正在处理，请稍候。");
        if (isDirty()) throw new Error("有未保存修改，请先保存，再评测或申请发布。");
        if (d.state === "archived" && !clearingRegression) throw new Error("草稿已归档，不能评测或申请发布。");
      };
      const saveEdits = async () => {
        if (reviewDirty()) throw new Error("有未保存的复核说明，请先保存复核，再保存方法。");
        if (d.state === "archived") throw new Error("草稿已归档，不能保存或试用。");
        const values = readFields();
        if ([...values.instructions].length > 40000) throw new Error("处理方法不能超过 40,000 字符。");
        const proposal = {...proposalFromBundle(d.bundle), ...Object.fromEntries(["name", "description", "instructions"].map(k => [k, values[k]])),
          selection: Object.fromEntries(["use_when", "not_for", "output"].map(k => [k, values[k]])),
          ...configurationProposal(values.configuration)};
        const saved = await draftAction("save", {draft_id:id, expected_revision:d.revision, request_key:crypto.randomUUID(), proposal, provenance:{kind:"revision"}});
        scope.assertCurrent();
        // Do not clear text changed while the save was pending, even if a host
        // enabled the disabled form or dispatched an input programmatically.
        savedFields = values;
        d.revision = saved.revision;
        d.tested_profiles = [];
        d.bundle = {manifest: {...d.bundle.manifest, ...Object.fromEntries(["name", "description", "selection", "profiles", "executionMode", "required_resources"].map(k => [k, proposal[k]])), resources:Object.keys(proposal.references)},
          resources: {"SKILL.md": proposal.instructions,...proposal.references}, content_hash: saved.content_hash};
        const trialSelect=$("#draft-test-profile"),selectedMode=trialSelect.value;
        trialSelect.replaceChildren();
        for(const profile of Object.keys(proposal.profiles)){const option=document.createElement('option');option.value=profile;option.textContent=profileLabel(profile);trialSelect.append(option);}
        trialSelect.value=Object.hasOwn(proposal.profiles,selectedMode)?selectedMode:Object.keys(proposal.profiles)[0];
        coverage = null;
        $("#skill-conversation-modes").replaceChildren();
        $("#skill-publication-profiles").innerHTML = "<legend>本次发布模式</legend><p>新修订需重新核对样例。</p>";
        if (reviewDirty()) throw new Error(`修订 ${d.revision} 已保存，但复核说明又有修改；请先保存复核，再刷新报告。`);
        retainedEvaluation = {value: readEvaluation(), baseline: savedEvaluation};
        readEvaluation = () => retainedEvaluation.value;
        $("#skill-quality-panel").replaceChildren();
        return saved;
      };
      const perform = async action => {
        if (busy || leaveGuard.busy() || !scope.current()) return;
        if (!initialReady) { error(new Error(initialNotice)); return; }
        busy = true; refreshState();
        try { await action(); } catch (e) { error(e); }
        finally { busy = false; refreshState(); }
      };
      editor.oninput = refreshState;
      if (d.personal_method) {
        modeSelect.onchange = refreshState;
        $("#draft-personal-enable").onclick = () => perform(async () => {
          if (isDirty() || d.personal_method.revision !== d.revision) throw new Error("请核对已保存修订后再启用。");
          d.personal_method = await personalCommand(request, scope, d.personal_method, "enable", {profile:modeSelect.value});
        });
        $("#draft-personal-disable").onclick = () => perform(async () => {
          d.personal_method = await personalCommand(request, scope, d.personal_method, "disable");
        });
      }
      let release = null;
      function invalidateRelease() {
        release = null;
        $("#draft-release-preview").replaceChildren();
        $("#draft-submit-button").textContent = "预览使用范围与选择影响";
      }
      $("#draft-submit").onchange = () => { invalidateRelease(); refreshState(); };
      editor.onsubmit = async e => {
        e.preventDefault();
        if (editor.reportValidity && !editor.reportValidity()) return;
        await perform(async () => {
          await saveEdits();
          if (isDirty()) { await renderSkillQuality(d, scope, controls); error(new Error(`修订 ${d.revision} 已保存，仍有未保存修改，请继续保存。`)); return; }
          await reloadDraft(id, leaveGuard.capture(), retainedEvaluation);
        });
      };
      const history = $("#draft-revision");
      let revisions = [...d.revisions], restore = null;
      function clearRestore() {
        restore = null;
        $("#draft-restore-preview").replaceChildren();
        $("#draft-restore").textContent = "查看恢复差异";
      }
      history.onchange = clearRestore;
      $("#draft-revision-search").oninput = clearRestore;
      function historyPage(more) {
        return perform(async () => {
          const search = $("#draft-revision-search");
          if (search.reportValidity && !search.reportValidity()) return;
          const target = search.value ? Number(search.value) : null;
          const page = await draftAction("revision_page", {draft_id:id, expected_revision:d.revision,
            ...(more ? {before:revisions.at(-1).revision} : target ? {target_revision:target} : {})});
          scope.assertCurrent();
          clearRestore();
          revisions = more ? [...revisions, ...page.items] : page.items;
          history.innerHTML = revisions.map(v => `<option value="${v.revision}">修订 ${v.revision}${publicationLabel(v)} · ${escapeHtml(new Date(v.created_at).toLocaleString())}</option>`).join("");
          if (page.items.length) history.value = String(page.items[0].revision);
          else $("#draft-restore-preview").textContent = "未找到此修订，请核对编号。";
          $("#draft-revision-more").hidden = !page.has_more;
        });
      }
      $("#draft-revision-more").onclick = () => historyPage(true);
      $("#draft-revision-find").onclick = () => historyPage(false);
      $("#draft-restore").onclick = async () => {
        const target = Number(history.value), expected = d.revision;
        if (!target) return error(new Error("请先选择需要恢复的修订。"));
        if (restore?.target !== target || restore.expected !== expected) {
          return perform(async () => {
            clearRestore();
            const previous = await draftAction("revision_preview", {draft_id:id, expected_revision:expected, target_revision:target});
            scope.assertCurrent();
            const changes = skillCandidateDiff(d.bundle, proposalFromBundle(previous.bundle));
            const display = value => escapeHtml(value === undefined ? "（无）" : typeof value === "string" ? value : JSON.stringify(value, null, 2));
            $("#draft-restore-preview").innerHTML = `<h4>当前修订 ${expected} → 恢复修订 ${target}${publicationLabel(revisions.find(r=>r.revision===target))}，将另存为修订 ${expected+1}</h4>
              <p>${changes.length ? "以下为保存内容的变化，未保存的编辑不会带入。" : "已保存的内容一致。"}</p>
              ${changes.map(c => `<details><summary>${escapeHtml(c.kind)} · ${escapeHtml(c.label)}</summary>
              <p>当前</p><pre>${display(c.before)}</pre><p>恢复后</p><pre>${display(c.after)}</pre></details>`).join("")}`;
            restore = {target, expected};
            $("#draft-restore").textContent = "确认恢复为新草稿修订";
          });
        }
        if (!await leaveGuard.request()) return;
        if (!scope.current() || restore?.target !== target || restore.expected !== expected) return;
        const permit = leaveGuard.capture();
        return perform(async () => {
          await draftAction("restore", {draft_id:id, expected_revision:expected, target_revision:target, request_key:crypto.randomUUID()});
          await reloadDraft(id, permit);
        });
      };
      $("#draft-test").onclick = async () => {
        if ((evaluationDirty() || reviewDirty()) && !await leaveGuard.request()) return;
        if (d.state === "archived") { error(new Error("草稿已归档，不能试用。")); return; }
        if (editor.reportValidity && !editor.reportValidity()) return;
        await perform(async () => {
          if (isDirty()) await saveEdits();
          scope.assertCurrent();
          if (isDirty()) { await renderSkillQuality(d, scope, controls); throw new Error(`修订 ${d.revision} 已保存，但仍有未保存修改；请再次保存后试用。`); }
          const profile = $("#draft-test-profile").value;
          if (!Object.hasOwn(d.bundle.manifest.profiles, profile)) throw new Error("请选择试用模式。");
          await startTrial({draft_id:id, expected_revision:d.revision, profile, name:d.bundle.manifest.name}, leaveGuard.capture());
        });
      };
      $("#draft-export").onclick=async()=>{try{const result=await draftAction("export",{draft_id:id});downloadJson(result, "skill-draft.json", scope);}catch(e){if(!scope.current()||isCancellation(e))return;error(e);}};
      $("#draft-archive").onclick = async () => {
        if (!await leaveGuard.request()) return;
        const permit = leaveGuard.capture();
        return perform(async () => {
          const receipt = await draftAction("archive", {draft_id:id, expected_revision:d.revision});
          await loadSkillDrafts(permit, receipt?.active_jobs);
        });
      };
      $("#draft-submit").onsubmit = async e => {
        e.preventDefault();
        try {
          requireSaved();
          const f = new FormDataType(e.target);
          const profiles = f.getAll("profiles");
          if (!profiles.length || !coverage || profiles.some(p => !coverage.some(c => c.profile === p && c.eligible))) throw new Error("请选择已有本修订输出样例的模式。");
          const audience = f.getAll("audience");
          if (!audience.length || audience.length > 100) throw new Error("请明确选择 1 至 100 名成员。清空选择不会自动改为本人。");
          const selection = {draft_id:id, expected_revision:d.revision, profiles, audience};
          const key = JSON.stringify([selection, displayedReportId]);
          const permit = leaveGuard.capture();
          await perform(async () => {
            if (release?.key !== key) {
              invalidateRelease();
              const result = await draftAction("release_preview", selection);
              scope.assertCurrent();
              $("#draft-release-preview").innerHTML = releaseSummary(result);
              $("#draft-release-preview").scrollIntoView?.({block:"nearest"});
              $("#draft-submit-button").textContent = "已核对范围，提交审批";
              release = {key, preview:result.preview_id};
              return;
            }
            const expected_preview = release.preview;
            invalidateRelease();
            await draftAction("submit", {...selection, expected_preview, expected_report_job_id:displayedReportId, request_key:crypto.randomUUID(), reason:f.get("reason")});
            await showSkillDraft(id, permit);
          });
        } catch (e) { error(e); }
      };
      const controls = {requireSaved, refreshState, perform, setCoverage: (value, reportId) => {invalidateRelease(); coverage = value; displayedReportId = reportId;},
        canSwitchReport: () => !busy && !leaveGuard.busy() && !reviewDirty(),
        setReviewForms: forms => {reviewForms = forms; leaveGuard.update();},
        reviewChanged: () => leaveGuard.update(),
        evaluation: () => retainedEvaluation,
        setEvaluationReader: read => {
          readEvaluation = read;
          if (!retainedEvaluation) savedEvaluation = JSON.stringify(read());
          retainedEvaluation = null;
          leaveGuard.update();
        },
        evaluationChanged: () => leaveGuard.update(),
        evaluationSaved: value => {savedEvaluation = JSON.stringify(value); leaveGuard.update();},
      };
      const loadInitialQuality = async () => {
        if (initialLoading || !scope.current()) return;
        initialLoading = true; refreshState();
        $("#skill-quality-panel").innerHTML = '<p role="status">正在加载草稿检查。</p>';
        try {
          await renderSkillQuality(d, scope, controls);
          scope.assertCurrent();
          initialReady = true;
          if ($("#draft-detail-error").textContent === initialNotice) $("#draft-detail-error").textContent = "";
        } catch (e) {
          if (!scope.current() || isCancellation(e)) return;
          // Keep the method editor and any later inputs intact. Retry only the
          // reads; no acknowledged state-changing operation is repeated.
          $("#skill-quality-panel").innerHTML = `<p role="status">草稿检查暂未加载：${escapeHtml(e.message)}</p><button type="button" id="skill-initial-retry" class="secondary">重试加载草稿检查</button>`;
          $("#skill-initial-retry").onclick = loadInitialQuality;
        } finally {
          initialLoading = false;
          if (scope.current()) refreshState();
        }
      };
      await loadInitialQuality();
      scope.assertCurrent();
      for(const r of d.requests){const p=document.createElement("p");p.textContent=`修订 ${r.draft_revision} · ${draftStatus[r.state]||r.state} ${r.published_version||""} ${r.decision_reason||""}`;if(r.state==="submitted"){const b=document.createElement("button");b.textContent="撤回申请";b.onclick=async()=>{if(!await leaveGuard.request())return;const permit=leaveGuard.capture();return perform(async()=>{await draftAction("withdraw",{request_id:r.request_id});await showSkillDraft(id,permit);});};p.append(b);}$("#draft-requests").append(p);}
    } catch(e){if(!scope.current()||isCancellation(e))return;root.textContent=e.message;}
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
  }

  function renderSkillWorkbenchHome(data) {
    const scope = getScope().replace("skill-workbench-home");
    updateGeneration = null;
    const draftAction = draftActions(scope);
    const root=$('#skill-workbench-home');
    const autoEnabled=data.scopes?.items.some(x=>x.scope===data.scope&&x.enabled);
    root.innerHTML=`<label class="draft-auto skill-create"><input id="skill-auto-scope" type="checkbox" ${autoEnabled?'checked':''}>允许从此工作台的新交互后台提炼（还需开启上方总开关）</label>
      <form id="skill-generate-form" class="draft-editor skill-create" hidden><p>${modelHint()}</p><label>想生成什么助手？<textarea id="skill-generate-material" required maxlength="16000" placeholder="做个周报助手，只整理我给的文字。"></textarea></label><button>后台生成草稿</button><p>可填写需求或粘贴选定过程。方法保存为私有草稿；偏好和事实单独提示。</p></form>
      <form id="skill-conversation" class="draft-editor skill-create" hidden><fieldset><legend>选择用于生成助手的对话回合</legend><p>${modelHint()}。仅列出可用的普通文字问答，按对话时间顺序提炼。</p><div id="skill-turns"></div></fieldset><button type="button" id="skill-turns-more" class="secondary" hidden>更早的回合</button><button id="skill-turns-submit" disabled>从选定回合生成草稿</button></form>
      <details id="skill-background-jobs"><summary>后台生成与评测</summary>
      <div class="draft-actions"><label>查找后台任务<input type="search" id="skill-job-query" maxlength="128" placeholder="助手名或任务编号"></label>
      <label class="check"><input type="checkbox" id="skill-job-pending">只看待采纳候选</label>
      <button id="skill-refresh-jobs" type="button" class="secondary">刷新任务</button></div>
      <p>待采纳指尚无采纳记录的候选。早期任务可能缺少记录，请核对草稿后再采用。</p>
      <div id="skill-jobs"></div><div class="draft-actions">
      <button type="button" class="secondary" id="skill-job-prev">上一页</button><span id="skill-job-page"></span>
      <button type="button" class="secondary" id="skill-job-next">下一页</button></div></details>`;
    const fail=e=>{if (scope.current() && !isCancellation(e)) $('#draft-error').textContent=e.message;};
    $('#skill-auto-scope').onchange=async e=>{try{await draftAction('scopes',{scope:data.scope,enabled:e.target.checked});}catch(err){if(!scope.current()||isCancellation(err))return;e.target.checked=!e.target.checked;fail(err);}};
    $('#skill-generate-form').onsubmit=async e=>{
      e.preventDefault();const button=e.target.querySelector('button');if(button.disabled)return;button.disabled=true;
      updateGeneration=null;
      try {
        const receipt=await draftAction('generate',{material:$('#skill-generate-material').value,request_key:crypto.randomUUID()});
        await trackGeneration(receipt);
      } catch(err){fail(err);}
      finally{if(scope.current())button.disabled=false;}
    };
    async function trackGeneration(receipt) {
      scope.assertCurrent();
      $('#skill-background-jobs').open=true;
      $('#draft-error').textContent='已加入后台生成队列，可继续其他工作。';
      let listed=false,listing=false,previousState='queued';
      const update=async items=>{
        if(!scope.current()||updateGeneration!==update)return;
        const job=items.find(item=>item.job_id===receipt.job_id);if(!job)return;
        const completed=job.result?.draft_id?'草稿已生成，可在“管理草稿”或后台任务中查看。':'提炼已完成，请在后台任务中查看结果。';
        if(job.state!==previousState){
          const message={queued:'已加入后台生成队列，可继续其他工作。',running:'正在后台生成草稿，可继续其他工作。',succeeded:completed,failed:`生成失败：${job.error||'请在后台任务中查看详情。'}`,canceled:'本次生成已取消。'}[job.state];
          if(message)$('#draft-error').textContent=message;
          previousState=job.state;
        }
        if(job.state!=='succeeded'||!job.result?.draft_id||listed||listing)return;
        listing=true;
        const listScope=scope.replace('generated-draft-list');
        try {
          const page=draftListPage, listState=page?.state()||'active';
          const latest=await scopedApi(listScope)('/api/skill-drafts?state='+listState);listScope.assertCurrent();
          if(updateGeneration!==update)return;
          if(draftListPage===page)page?.update(latest,listState);
          listed=true;$('#draft-error').textContent=completed;
        } catch(error) {
          if(scope.current()&&updateGeneration===update&&!isCancellation(error))$('#draft-error').textContent='草稿已生成；列表暂未刷新，可在后台任务中查看草稿或点击“刷新任务”。';
        } finally {listing=false;}
      };
      updateGeneration=update;
      try {await refreshSkillJobs();}
      catch(error){if(scope.current()&&!isCancellation(error))$('#draft-error').textContent='已加入后台生成队列；进度暂未刷新，可稍后点击“刷新任务”。';}
    }
    const conversation = $('#skill-conversation');
    const turns = $('#skill-turns'), more = $('#skill-turns-more'), generate = $('#skill-turns-submit');
    const trigger = $('#draft-extract'), fieldset = conversation.querySelector('fieldset');
    const selected = new Set();
    let before = null, instanceId = null, loading = false, submitting = false, requestKey, source = null;
    function updateTurnControls() {
      trigger.disabled = more.disabled = fieldset.disabled = submitting || loading;
      generate.disabled = submitting || loading || !selected.size;
    }
    function selectionChanged() {
      requestKey = crypto.randomUUID();
      updateTurnControls();
    }
    const changedMessage = "会话或宿主已变化，请重新选择回合。";
    function stillCurrent(ref, instance) {
      if (!ref) return true;
      const view = state.conversation;
      const host = modelHost();
      return !state.conversationBlocked && view?.access !== "unavailable" &&
        ref.webPage === state.webPage && ref.conversation_id === (view?.create ? null : view?.activeId) &&
        ref.epoch === (view?.create ? null : view?.epoch) && host?.instanceId === instance &&
        host.expectedRevision === ref.expectedRevision;
    }
    function clearTurns() {
      turns.replaceChildren();
      selected.clear();
      source = before = instanceId = null;
      conversation.hidden = more.hidden = true;
      updateTurnControls();
    }
    checkTurns = () => {
      if (scope.current() && !stillCurrent(source, instanceId)) {
        clearTurns();
        fail(new Error(changedMessage));
      }
    };
    scope.defer(() => { checkTurns = null; clearTurns(); });
    async function loadTurns(append) {
      if (loading || submitting) return;
      loading = true;
      if (!append) clearTurns();
      const route = modelHost();
      updateTurnControls();
      try {
        const params = new URLSearchParams();
        if (append) params.set("before", before);
        if (state.webPage) params.set("webPage", state.webPage);
        const page = await scopedApi(scope)('/api/skill-conversation' + (params.size ? '?' + params : ''));
        scope.assertCurrent();
        const current = page.source === "unified" ? {
          conversation_id:page.conversation_id, epoch:page.epoch, webPage:state.webPage,
          expectedRevision:route?.expectedRevision,
        } : null;
        if (!stillCurrent(current, page.instance_id) ||
            (append && (instanceId !== page.instance_id || JSON.stringify(source) !== JSON.stringify(current)))) {
          clearTurns();
          throw new Error(changedMessage);
        }
        source = current;
        if (!append) {
          if ($('#draft-error').textContent === changedMessage) $('#draft-error').textContent = "";
          selectionChanged();
        }
        instanceId = page.instance_id;
        before = page.before;
        more.hidden = !before;
        for (const turn of page.items) {
          const line = document.createElement('div'), label = document.createElement('label');
          const check = document.createElement('input'); check.type='checkbox';
          check.onchange=()=>{ if(check.checked) selected.add(turn.turn_id || turn.dispatch_id); else selected.delete(turn.turn_id || turn.dispatch_id); selectionChanged(); };
          const date = new Date(turn.created_at).toLocaleString();
          const origin = source ? (turn.channel === "telegram" ? "私聊" : "网页") + " · " + turn.instance_id + " · " : "";
          label.append(check, document.createTextNode(date+' · '+origin+turn.question.slice(0,100)));
          const text = document.createElement('pre');
          text.textContent = '用户：'+turn.question+'\n助手：'+turn.answer;
          const details = document.createElement('details'), summary = document.createElement('summary');
          summary.textContent = '查看这轮问答'; details.append(summary,text);
          line.append(label,details); turns.append(line);
        }
        if (!append && !page.items.length) turns.textContent = source ?
          '当前会话暂无可用于提炼的纯文字问答。业务材料、附件和受限引用不会列出。' : '当前宿主暂无已完成的纯文字对话。';
        conversation.hidden=false;
      } catch (e) { fail(e); }
      finally { if(scope.current()) { loading=false;updateTurnControls(); } }
    }
    trigger.onclick=()=>loadTurns(false);
    more.onclick=()=>loadTurns(true);
    conversation.onsubmit=async event=>{
      event.preventDefault();
      if(submitting || loading || !selected.size) return;
      submitting=true;updateTurnControls();
      try {
        if (!stillCurrent(source, instanceId)) {
          clearTurns();
          throw new Error(changedMessage);
        }
        const receipt = await scopedApi(scope)('/api/skill-conversation',{method:'POST',csrf:true,
          body:{instance_id:instanceId,request_key:requestKey,
            ...(source ? {...source, turn_ids:[...selected]} : {dispatch_ids:[...selected]})}});
        scope.assertCurrent();
        clearTurns();
        await trackGeneration(receipt);
      } catch (e) { fail(e); }
      finally { if(scope.current()) {submitting=false;updateTurnControls();} }
    };
    const findJobs = () => refreshSkillJobs({params:{query:($("#skill-job-query").value || "").trim(),pending:!!$("#skill-job-pending").checked}, prior:[]}).catch(fail);
    $("#skill-refresh-jobs").onclick = $("#skill-job-pending").onchange = findJobs;
    $("#skill-job-query").onkeydown = e => { if(e.key === "Enter") { e.preventDefault(); return findJobs(); } };
    $("#skill-job-next").onclick = () => jobPage.next && refreshSkillJobs({
      params:{...jobPage.params, cursor:jobPage.next}, prior:[...jobPage.prior, jobPage.params]}).catch(fail);
    $("#skill-job-prev").onclick = () => jobPage.prior.length && refreshSkillJobs({
      params:jobPage.prior.at(-1), prior:jobPage.prior.slice(0,-1)}).catch(fail);
    showJobPage(data.jobs || {items:[]}, {params:{}, prior:[]});
  }

  function showJobPage(data, page, tracked=[]) {
    jobPage = {...page, next:data.next_cursor};
    $("#skill-job-prev").disabled = !page.prior.length;
    $("#skill-job-next").disabled = !data.next_cursor;
    $("#skill-job-page").textContent = "第 " + (page.prior.length+1) + " 页";
    renderSkillJobs(data.items, tracked);
  }
  async function refreshSkillJobs(page=jobPage) {
    const scope = getScope().replace("skill-jobs-request");
    const action = draftActions(scope);
    const data = await action("jobs", page.params);
    const otherPage = page.params.cursor || page.params.pending || page.params.query;
    const tracked = otherPage && (updateEvaluation || updateGeneration) ? (await action("jobs")).items : [];
    scope.assertCurrent();
    showJobPage(data, page, tracked);
    const updates = [...data.items, ...tracked];
    await updateEvaluation?.(updates);
    await updateGeneration?.(updates);
  }
  function openBackgroundJob(jobId) {
    const panel=$('#skill-background-jobs');if(panel)panel.open=true;
    const job=[...$('#skill-jobs').querySelectorAll('[data-background-job]')].find(node=>node.dataset.backgroundJob===jobId);
    const report=job?.querySelector('[data-report-job]');if(report)report.open=true;
    (job||panel)?.scrollIntoView?.({block:'nearest',behavior:'smooth'});
  }
  function renderSkillJobs(items, tracked=[]) {
    const scope = getScope();
    const view = scope;
    const draftAction = draftActions(scope);
    const root=$('#skill-jobs');if(!root)return;
    const openReports = new Set([...root.querySelectorAll('[data-report-job]')].filter(d => d.open).map(d => d.dataset.reportJob));
    const openCandidates = new Set([...root.querySelectorAll('[data-candidate-job]')].filter(d => d.open).map(d => d.dataset.candidateJob));
    scope.clearTimer(state.skillJobTimer);
    if(state.activeView==='skills'&&[...items,...tracked].some(j=>['queued','running'].includes(j.state)))state.skillJobTimer=scope.timeout(()=>refreshSkillJobs().catch(e=>{if(scope.current()&&!isCancellation(e))$('#draft-error').textContent=e.message;}),3000);
    const labels={queued:'排队中',running:'执行中',succeeded:'已完成',failed:'失败',canceled:'已取消'};
    const kinds={method:'可复用方法',preference:'个人偏好',fact:'业务事实',none:'无需沉淀'};
    root.innerHTML=items.map(j=>`<article class="skill-job" data-background-job="${escapeHtml(j.job_id)}"><p><strong>${j.kind==='evaluation'?'独立评测':'方法提炼'}</strong> · ${labels[j.state]}${j.kind==='evaluation'?` · ${escapeHtml(j.name || '助手')} · 修订 ${escapeHtml(j.revision)}${j.progress_stats?'':` · 已完成 ${j.progress} 项`}`:''}</p>
      <p>${escapeHtml(j.result?.candidate?.name || "")} · ${escapeHtml(j.created_at ? new Date(j.created_at).toLocaleString() : "")} · ${escapeHtml(j.job_id)}</p>
      ${skillOriginHtml(j.model_origin,{job:true})}${skillProgressHtml(j.progress_stats,{kind:j.kind})}
      ${j.result?`<p>${escapeHtml(kinds[j.result.classification]||'')} ${escapeHtml(j.result.summary||j.result.message||'')}</p>`:''}
      ${j.error?`<p role="status">${j.draft_archived?'原失败记录：':''}${escapeHtml(j.error)}</p>`:''}
      ${j.draft_archived?'<p>草稿已归档，当前不能重试。</p>':''}
      ${j.kind==='evaluation' && j.result?.rows ? `<details data-report-job="${escapeHtml(j.job_id)}"><summary>查看本次报告</summary>${skillReportHtml(j.result)}</details>` : ''}
      ${j.result?.draft_id?`<button type="button" class="secondary" data-open-draft="${escapeHtml(j.result.draft_id)}">查看草稿</button>`:''}
      ${(j.result?.similar||[]).map(x=>`<button type="button" class="secondary" data-open-draft="${escapeHtml(x.draft_id)}">相似草稿：${escapeHtml(x.name)}</button>`).join('')}
      ${j.result?.candidate?`<details data-candidate-job="${escapeHtml(j.job_id)}"><summary>查看候选方法并采用</summary><pre>${escapeHtml(j.result.candidate.instructions)}</pre><button type="button" class="secondary" data-adopt-job="${j.job_id}">另存为新草稿</button>${(j.result.similar||[]).map(x=>`<button type="button" class="secondary" data-preview-adopt="${escapeHtml(j.job_id)}" data-adopt-target="${escapeHtml(x.draft_id)}">对比并更新“${escapeHtml(x.name)}”</button>`).join('')}</details>`:''}
      ${['queued','running'].includes(j.state)?`<button type="button" class="secondary" data-job-action="cancel_job" data-job="${j.job_id}">取消</button>`:''}
      ${j.state==='failed'&&!j.draft_archived&&j.attempts<3?`<button type="button" class="secondary" data-job-action="retry_job" data-job="${j.job_id}">重试</button>`:''}</article>`).join('')||'<p>暂无后台任务。</p>';
    root.querySelectorAll('[data-report-job]').forEach(d => {d.open = openReports.has(d.dataset.reportJob);});
    root.querySelectorAll('[data-candidate-job]').forEach(d => { d.open = openCandidates.has(d.dataset.candidateJob); });
    root.querySelectorAll('[data-open-draft]').forEach(b=>b.onclick=()=>showSkillDraft(b.dataset.openDraft));
    root.querySelectorAll('[data-adopt-job]').forEach(b => {
      const pending = pendingAdoptions(view);
      b.onclick = async () => {
        const jobId = b.dataset.adoptJob;
        if (pending.has(jobId) || !scope.current()) return;
        pending.add(jobId); refreshAdoptionButtons(view);
        try {
          await navigateAfterAction(scope, async permit => {
            const saved = await draftAction('adopt', {job_id:jobId, request_key:crypto.randomUUID()});
            await reloadDraft(saved.draft_id, permit);
          });
        } catch(e) { if(scope.current() && !isCancellation(e)) $('#draft-error').textContent=e.message; }
        finally { pending.delete(jobId); refreshAdoptionButtons(view); }
      };
    });
    refreshAdoptionButtons(view);
    root.querySelectorAll('[data-preview-adopt]').forEach(b => b.onclick = () => {
      const job = items.find(j => j.job_id === b.dataset.previewAdopt);
      if (job) return previewCandidateReplacement(job, b.dataset.adoptTarget);
    });
    root.querySelectorAll('[data-job-action]').forEach(b=>b.onclick=async()=>{try{await draftAction(b.dataset.jobAction,{job_id:b.dataset.job});await refreshSkillJobs();}catch(e){if(!scope.current()||isCancellation(e))return;$('#draft-error').textContent=e.message;}});
  }

  async function previewCandidateReplacement(job, targetId) {
    if (leaveGuard.busy()) return;
    const view = getScope();
    const scope = view.replace("skill-candidate-preview");
    const draftAction = draftActions(scope);
    const root = $('#skill-candidate-preview');
    if (!root) return;
    rememberCandidate?.();
    rememberCandidate = null;
    root.dataset.adoptJob = job.job_id;
    root.innerHTML = '<p role="status">正在读取目标草稿，核对替换差异。</p>';
    try {
      const candidate = structuredClone(job.result.candidate);
      const target = await draftAction('get', {draft_id:targetId});
      scope.assertCurrent();
      const expectedRevision = target.revision;
      const changes = skillCandidateDiff(target.bundle, candidate);
      const removals = skillCandidateRemovals(changes);
      const options = candidateAdditions(target.bundle, candidate);
      const partial = options.length ? `<fieldset><legend>按条补充到原草稿</legend>
        <p>只追加勾选的内容。原有模式、依赖和资料全部保留。补充验收条件后仍需实际测试。</p>
        ${options.map(({label,value},i) => `<label class="check"><input type="checkbox" data-candidate-part="${i}"><span>${label}<pre>${escapeHtml(value)}</pre></span></label>`).join("")}
        <button id="candidate-append" type="button">只追加勾选内容</button></fieldset>` : "";
      const display = value => value === undefined ? '（无）' : typeof value === 'string' ? value : JSON.stringify(value, null, 2);
      root.innerHTML = `<h3>核对“${escapeHtml(target.bundle.manifest.name)}”的更新</h3>
        ${partial}<h4>整份替换前核对</h4>
        <p>目标：修订 ${expectedRevision}。候选会完整替换本草稿的方法、适用范围、模式与依赖、参考资料及必读清单；不会自动合并。旧修订保留，已发布版本不变。</p>
        <p>${changes.length ? `发现 ${changes.length} 项变化，请核对新增、修改和移除项。` : '候选与目标方法内容一致。'}</p>
        ${removals.length ? `<div role="note"><strong>替换将移除以下内容</strong><ul>${removals.map(item => `<li>${escapeHtml(item)}</li>`).join('')}</ul><p>下方可展开查看完整前后内容。</p></div>` : ''}
        ${changes.map(c => `<details><summary>${escapeHtml(c.kind)} · ${escapeHtml(c.label)}</summary><p>当前修订 ${expectedRevision}</p><pre>${escapeHtml(display(c.before))}</pre><p>替换后</p><pre>${escapeHtml(display(c.after))}</pre></details>`).join('')}
        <div class="draft-actions"><button id="candidate-save-new" type="button" class="secondary">另存为新草稿</button><button id="candidate-replace" type="button">确认替换为新修订</button><button id="candidate-refresh" type="button" class="secondary">重新查看差异</button></div><p id="candidate-replace-status" role="status"></p>`;
      const checkKey = JSON.stringify([job.job_id, targetId, expectedRevision]);
      const parts = [...root.querySelectorAll("[data-candidate-part]")];
      for (const part of parts) part.checked = candidateChecks.get(checkKey)?.has(part.dataset.candidatePart) || false;
      rememberCandidate = () => {
        const checked = parts.filter(el => el.checked).map(el => el.dataset.candidatePart);
        if (checked.length) candidateChecks.set(checkKey, new Set(checked));
        else candidateChecks.delete(checkKey);
      };
      const pending = pendingAdoptions(view);
      const adopt = async (replace, selected = null) => {
        if (pending.has(job.job_id) || !scope.current()) return;
        pending.add(job.job_id); refreshAdoptionButtons(view);
        try {
          await navigateAfterAction(scope, async permit => {
            // The revision belongs to the displayed comparison. Never re-read it
            // at confirmation: a newer draft must conflict, not be overwritten.
            const saved = selected ? await draftAction('save', {
              draft_id:targetId, expected_revision:expectedRevision, request_key:crypto.randomUUID(),
              candidate_job_id:job.job_id, proposal:appendToProposal(target.bundle, selected),
              provenance:{kind:"revision", summary:"从方法候选逐条追加", complete:false}
            }) : await draftAction('adopt', {job_id:job.job_id, request_key:crypto.randomUUID(),
              ...(replace ? {draft_id:targetId, expected_revision:expectedRevision} : {})});
            scope.assertCurrent();
            await reloadDraft(saved.draft_id, permit);
          });
        } catch(e) {
          if (scope.current() && !isCancellation(e)) $('#candidate-replace-status').textContent = `${e.message}。可重新查看差异后再操作；不会自动重试替换。`;
        } finally {
          pending.delete(job.job_id); refreshAdoptionButtons(view);
        }
      };
      if (options.length) $('#candidate-append').onclick = () => {
        const selected = [...root.querySelectorAll('[data-candidate-part]')].filter(el => el.checked)
          .map(el => options[Number(el.dataset.candidatePart)]);
        if (!selected.length) {
          $('#candidate-replace-status').textContent = "请先勾选要补充的内容。";
          return;
        }
        return adopt(false, selected);
      };
      $('#candidate-save-new').onclick = () => adopt(false);
      $('#candidate-replace').onclick = () => adopt(true);
      $('#candidate-refresh').onclick = () => { if (!pending.has(job.job_id)) return previewCandidateReplacement(job, targetId); };
      refreshAdoptionButtons(view);
    } catch(e) { if(scope.current() && !isCancellation(e)) root.textContent=e.message; }
  }

  function recipientList(initial, scope, target) {
    const root = $("#skill-recipients");
    const selected = new Map((initial.selected || initial.items.slice(0,1)).map(m => [m.subject,m]));
    root.innerHTML = `<legend>使用范围</legend><p>新版沿用当前分配，首次发布默认选本人。取消勾选会移除该成员。</p>
      <div id="skill-picked-members"></div><div class="draft-actions">
        <label>查找成员<input type="search" maxlength="100" id="skill-member-query" placeholder="姓名或编号"></label>
        <button type="button" class="secondary" id="skill-member-find">查找成员</button></div>
      <div id="skill-member-page"></div><button type="button" class="secondary" id="skill-member-more">更多成员</button>
      <p id="skill-member-status" role="status"></p>`;
    let members = new Map(), cursor, query = "";
    const search = $("#skill-member-query"), more = $("#skill-member-more");
    const status = $("#skill-member-status");
    function draw() {
      const line = (m, checked) => `<label class="check"><input type="checkbox" name="audience" value="${escapeHtml(m.subject)}" ${checked ? "checked" : ""}>${escapeHtml(m.name)}（${escapeHtml(m.subject)}）</label>`;
      $("#skill-picked-members").innerHTML = `<strong>已选 ${selected.size} 人</strong>` + [...selected.values()].map(m => line(m,true)).join("");
      $("#skill-member-page").innerHTML = [...members.values()].filter(m => !selected.has(m.subject)).map(m => line(m,false)).join("") || "<p>当前没有其他匹配成员。</p>";
      more.hidden = !cursor;
      status.textContent = !selected.size || selected.size>100 ? "请明确选择 1 至 100 名成员。" : "";
    }
    function receive(page, append) {
      if (!append) members.clear();
      for (const member of page.items) members.set(member.subject, member);
      cursor = page.next_cursor;
      draw();
    }
    receive(initial, false);
    root.onchange = e => {
      const input = e.target;
      if (input.name !== "audience") return;
      const member = selected.get(input.value) || members.get(input.value);
      if (!member) return;
      if (input.checked) selected.set(input.value, member);
      else {selected.delete(input.value); members.set(input.value, member);}
      draw();
    };
    async function load(append) {
      const request = scope.replace("skill-member-list");
      const term = search.value.trim();
      append = append && term === query;
      try {
        const page = await draftActions(request)("recipients", {...target, query:term, ...(append ? {cursor} : {})});
        request.assertCurrent();
        if (term !== search.value.trim()) return;
        query = term;
        receive(page, append);
      } catch (e) {if(request.current() && !isCancellation(e)) status.textContent=e.message;}
    }
    search.onkeydown = e => {if(e.key==="Enter") { e.preventDefault(); return load(false); }};
    $("#skill-member-find").onclick = () => load(false);
    more.onclick = () => load(true);
  }

  function releaseSummary({before, audience, profiles, added, removed, version, impact}) {
    const members = values => values.map(value => escapeHtml(value)).join("、") || "无";
    const modes = rows => rows.map(p => escapeHtml(profileLabel(p)) + "（" + escapeHtml(p) + "）").join("、");
    const changes = audience.filter(s => Object.hasOwn(before,s)).map(s => {
      const lost = before[s].filter(p => !profiles.includes(p)), extra = profiles.filter(p => !before[s].includes(p));
      if (!lost.length && !extra.length) return "";
      return `<li>${escapeHtml(s)}${lost.length ? " · 缩减模式 " + modes(lost) : ""}${extra.length ? " · 新增模式 " + modes(extra) : ""}</li>`;
    }).join("");
    return `<h4>发布前核对 · 拟发布 ${escapeHtml(version)}</h4>
      <p>当前范围（${Object.keys(before).length} 人）</p>
      <ul>${Object.entries(before).map(([who, list]) => `<li>${escapeHtml(who)} · ${modes(list)}</li>`).join("") || "<li>尚无分配</li>"}</ul>
      <p>拟发布给 ${members(audience)} · ${modes(profiles)}</p>
      <p>新增成员 · ${members(added)}</p><p><strong>移除成员 · ${members(removed)}</strong></p>
      ${changes ? `<ul>${changes}</ul>` : ""}<p>审批通过后生效。被移除成员及缩减模式的原有绑定将失效。</p>
      <h4>统一会话选择规则 · ${impact.recipients} 名接收人</h4>
      <p>按名称需要澄清 ${impact.name_conflicts} 人。普通周报请求可自动选中本助手 ${impact.weekly_selected} 人，有多个候选 ${impact.weekly_conflicts} 人，原先能自动选择、更新后不能自动选择 ${impact.weekly_lost} 人。</p>
      <p>名称唯一但还须选择模式的有 ${impact.mode_required || 0} 人。预览按当前分配计算，不带个人默认设置。为保护隐私只汇总影响人数。</p>
      ${impact.separate.length ? `<p>统一会话不可选的模式 · ${modes(impact.separate)}</p>` : ""}
      ${Object.values(impact.commands).map(command => `<p>发布后可按 ID 指定，请替换请求内容</p><pre>${escapeHtml(command)}</pre>`).join("")}
      <h4>模型预测</h4><p>未运行模型。以上结果只验证选择规则，无法预测模型的回答。</p>`;
  }

  async function renderSkillQuality(d, scope, controls) {
    const revision = d.revision;
    const draftAction = draftActions(scope);
    const [quality, recipients]=await Promise.all([draftAction('inspect',{draft_id:d.draft_id}),draftAction('recipients',{draft_id:d.draft_id, expected_revision:revision})]);
    scope.assertCurrent();
    if (d.revision !== revision) return;
    const root=$('#skill-quality-panel');if(!root)return;
    const channels = Object.entries(quality.conversation_modes || {});
    const savedProfileLabel = (id, withCode = false) => {
      const label = profileLabel(id, quality.conversation_modes?.[id]?.mode);
      return withCode && label !== id && !label.endsWith(" · " + id) ? label + "（" + id + "）" : label;
    };
    for (const option of $("#draft-test-profile").options || []) option.textContent = savedProfileLabel(option.value);
    $('#skill-conversation-modes').innerHTML = channels.length ?
      `<h4>统一会话 · 已保存修订 ${d.revision}</h4><ul>${channels.map(([key, info]) =>
        `<li>${escapeHtml(savedProfileLabel(key))} · ${escapeHtml(info.message)}</li>`).join("")}</ul>` : "";
    root.innerHTML=`<h4>方法检查与版本对照</h4><p>当前草稿修订 ${d.revision} · ${quality.published_version?'线上 '+escapeHtml(quality.published_version):'尚未发布'}</p>
      <p>${escapeHtml(quality.diagnostics.message)}</p>${quality.diagnostics.checks.map(c=>`<p>${c.level==='warning'?'待完善':'已识别'}：${escapeHtml(c.message)}</p>`).join('')}
      <details><summary>与线上版本的差异（${quality.diff.length} 项）</summary>${quality.diff.map(c=>`<p>${escapeHtml(c.field)}</p><pre>${escapeHtml(c.diff??JSON.stringify({原来:c.before,现在:c.after},null,2))}</pre>`).join('')}</details>
      <button id="skill-standard-export" class="secondary" type="button">导出标准 Skill 文件包</button><p id="skill-standard-export-state" role="status"></p>
      <h4>独立评测</h4><p>仅使用合成文字，无业务工具。输入简短问题及可检查的期望；断言不会提供给被测模型。适用场景判断仅检查方法说明，不证明宿主实际选择或加载。</p>
      <button id="skill-refresh-report" type="button" class="secondary">刷新复核报告</button><p id="skill-report-state" role="status"></p>
      <div id="skill-evaluation-report"></div>
      <p id="skill-regression-status"></p><div class="draft-actions">
      <button id="skill-pin-regression" type="button" class="secondary" hidden>将本次评测题目设为常用回归题</button>
      <button id="skill-use-regression" type="button" class="secondary" hidden>使用常用回归题</button>
      <button id="skill-replace-regression" type="button" class="secondary" hidden>用固定题替换当前题目</button>
      <button id="skill-clear-regression" type="button" class="secondary" hidden>取消固定</button></div>
      <button id="skill-reuse-cases" class="secondary" type="button" hidden>用上次样例重测</button><p id="skill-reuse-source" hidden></p>
      <form id="skill-eval-form" class="draft-editor"><p>${modelHint()}</p><div id="skill-eval-cases"></div><div class="draft-actions"><button id="skill-add-case" type="button" class="secondary">添加样本</button><label>每项重复<select name="repeats"><option>1</option><option>2</option><option>3</option></select></label><button type="button" id="skill-save-pending" class="secondary">保存待测题目</button><button id="skill-eval-submit">启动独立评测</button></div><p id="skill-eval-state" role="status">可先保存待测题目，稍后再启动评测；保存不代表评测通过。</p><button id="skill-eval-open-job" type="button" class="secondary" hidden>查看本次后台任务</button></form>
      <h4>我的近期反馈</h4><p>反馈用于发现需要检查的问题，不代表独立评测通过。</p><button type="button" id="skill-refresh-feedback" class="secondary">刷新反馈进度</button><p id="skill-feedback-state" role="status"></p><div id="skill-feedback-list"></div>`;
    let reportRequest = 0;
    function bindReport(preserveSelection = false) {
      const report = quality.evaluation;
      $('#skill-evaluation-report').innerHTML = skillReportHtml(report, quality.comparison, true);
      const reviewForms = [...root.querySelectorAll('[data-review-row]')];
      const reviewValue = form => JSON.stringify({status:form.querySelector('[name=review_status]').value,note:form.querySelector('[name=review_note]').value});
      for (const form of reviewForms) {
        let version = report.reviews?.[form.dataset.reviewRow]?.version || 0;
        form.dataset.savedReview = reviewValue(form);
        form.oninput = form.onchange = controls.reviewChanged;
        form.onsubmit = async event => {
          event.preventDefault();
          const value = reviewValue(form), fields = JSON.parse(value), status = form.querySelector('[role=status]');
          await controls.perform(async () => {
            try {
              ++reportRequest;
              const saved = await request('/api/skill-report-reviews', {method:'POST', csrf:true, scope,
                body:{job_id:report.job_id,row_key:form.dataset.reviewRow,...fields,expected_version:version}});
              scope.assertCurrent(); version = saved.version; form.dataset.savedReview = value;
              report.reviews ||= {}; report.reviews[form.dataset.reviewRow] = saved;
              root.querySelector('[data-review-summary]').textContent = skillReviewSummary(report);
              status.textContent = value === reviewValue(form) ? '复核已保存。' : '已保存刚才的复核，当前仍有未保存修改。';
              controls.reviewChanged();
              await refreshFeedback();
            } catch(error) {if(scope.current()&&!isCancellation(error))status.textContent=error.message;}
          });
        };
      }
      controls.setReviewForms(reviewForms);
      const modes = $('#skill-publication-profiles');
      const priorSelection = preserveSelection ? new Set([...modes.querySelectorAll('input[name="profiles"]:checked')].map(input => input.value)) : null;
      const coverage = skillPublicationCoverage(d, report, quality.publication_evidence);
      modes.innerHTML = '<legend>本次发布模式</legend>' +
        (quality.publication_evidence?.shared?.reason ? `<p>${escapeHtml(quality.publication_evidence.shared.reason)}</p>` : '') + coverage.map(c =>
        `<label><input type="checkbox" name="profiles" value="${escapeHtml(c.profile)}" ${!c.eligible ? 'disabled' : !priorSelection || priorSelection.has(c.profile) ? 'checked' : ''}> ${escapeHtml(savedProfileLabel(c.profile, true))} — ${escapeHtml(c.evidence)}
          ${quality.conversation_modes?.[c.profile]?.message ? `<small>${escapeHtml(quality.conversation_modes[c.profile].message)}</small>` : ""}</label>`).join('');
      controls.setCoverage(coverage, report?.job_id || null);
      $('#skill-pin-regression').hidden = !report || d.state === "archived";
      const previous = quality.previous_report;
      $('#skill-reuse-cases').hidden = !previous;
      $('#skill-reuse-source').hidden = !previous;
      $('#skill-reuse-source').textContent = previous ? `来源：修订 ${previous.revision} 的上次评测。仅复用问题和验收条件，不继承通过结论。` : '';
    }
    bindReport();
    recipientList(recipients, scope, {draft_id:d.draft_id, expected_revision:revision});
    const profiles = Object.keys(d.bundle.manifest.profiles);
    const evalNotice = (message, selector = '#skill-eval-state', role = 'status', scroll = true) => {
      if (!scope.current()) return;
      const notice = $(selector); notice.setAttribute('role', role); notice.textContent = message;
      if(scroll)notice.scrollIntoView?.({block:'nearest',behavior:'smooth'});
    };
    const evalError = (error, selector) => {if (scope.current() && !isCancellation(error)) evalNotice(error.message, selector, 'alert');};
    async function refreshReport(expectedJob = null, automatic = false) {
      const ticket = ++reportRequest;
      const notice = message => evalNotice(message, '#skill-report-state', 'status', !automatic);
      const canSwitch = () => {
        if (controls.canSwitchReport()) return true;
        notice('当前报告保留在页面上。请先保存复核或等当前操作完成，再刷新复核报告。');
        return false;
      };
      try {
        if (!canSwitch()) return;
        const latest = await draftAction('inspect', {draft_id:d.draft_id});
        scope.assertCurrent();
        if (ticket !== reportRequest || d.revision !== revision || !canSwitch()) return;
        const latestRevision = latest.publication_evidence?.revision ?? latest.evaluation?.revision;
        if (latestRevision != null && latestRevision !== revision) {
          notice('草稿修订已变化，请重新打开草稿核对当前修订。');
          return;
        }
        if (expectedJob && latest.evaluation?.job_id !== expectedJob) {
          notice('最新报告已变化。可在后台任务查看本次结果，或刷新复核报告查看最新结果。');
          return;
        }
        Object.assign(quality, {evaluation:latest.evaluation, publication_evidence:latest.publication_evidence,
          comparison:latest.comparison, regression:latest.regression, previous_report:latest.previous_report});
        bindReport(true);
        refreshRegression();
        controls.refreshState();
        notice(quality.evaluation ? '复核报告已更新，本次发布模式已按这份报告核对。' : '本修订尚无独立评测报告。');
        if (!automatic) $('#skill-evaluation-report').scrollIntoView?.({block:'start',behavior:'smooth'});
      } catch (error) {
        if (scope.current() && ticket === reportRequest && !isCancellation(error)) notice(`复核报告暂未更新：${error.message}。可点击刷新复核报告重试。`);
      }
    }
    $('#skill-refresh-report').onclick = () => refreshReport();

    const caseFields = ['prompt', 'profile', 'kind', 'contains', 'excludes'];
    const readCase = node => ({...Object.fromEntries(caseFields.map(key => [key, node.querySelector(`[name=${key}]`).value])),
      ...(node.dataset.feedbackId ? {feedback_id:node.dataset.feedbackId} : {})});
    const caseValues = seed => ({prompt:seed.prompt || '', profile:profiles.includes(seed.profile) ? seed.profile : '',
      kind:seed.kind === 'trigger' ? (seed.expected_trigger ? 'trigger_true' : 'trigger_false') : 'output',
      contains:(seed.contains || []).join('\n'), excludes:(seed.excludes || []).join('\n'), ...(seed.feedback_id ? {feedback_id:seed.feedback_id} : {})});
    const add=(seed, source = '', placeholder = false)=>{
      if (!scope.current()) return;
      const cases=$('#skill-eval-cases');if(cases.children.length>=12)return;
      const missingProfile = seed && !profiles.includes(seed.profile);
      const node=document.createElement('fieldset');node.dataset.initialPlaceholder=String(placeholder);node.dataset.feedbackId=seed?.feedback_id || '';node.innerHTML=`<legend>验收样例</legend><p data-case-source></p><label>问题<textarea name="prompt" required maxlength="3000" placeholder="整理成周报：计划修复登录问题。"></textarea></label>
        <label>模式<select name="profile" required>${missingProfile ? '<option value="">请选择当前修订的模式</option>' : ''}${profiles.map(p=>`<option value="${escapeHtml(p)}">${escapeHtml(savedProfileLabel(p, true))}</option>`).join('')}</select></label>
        <label>测试内容<select name="kind"><option value="output">回答质量</option><option value="trigger_true">适用场景：应该使用</option><option value="trigger_false">适用场景：不应使用</option></select></label>
        <label>应包含（每行一项）<textarea name="contains" placeholder="计划"></textarea></label><label>不应包含（每行一项）<textarea name="excludes" placeholder="已修复"></textarea></label><button type="button" class="secondary">移除此样本</button>`;
      node.querySelector('[data-case-source]').textContent = source + (missingProfile ? ` 原模式${seed.profile && seed.profile !== 'unknown' ? `“${seed.profile}”已不在当前修订` : '未记录'}，请明确选择当前模式。` : '');
      const values = caseValues(seed || {profile:profiles[0]});
      for (const key of caseFields) node.querySelector(`[name=${key}]`).value = values[key];
      node.querySelector('button').onclick=()=>{node.remove();controls.evaluationChanged();};cases.append(node);controls.evaluationChanged();
    };
    const reuse = (seeds, source, repeats, replace = false) => {
      try {
        controls.requireSaved();
        const container = $('#skill-eval-cases'), existing = [...container.children];
        const repeatControl = $('#skill-eval-form').querySelector('[name=repeats]');
        const blank = existing.length === 1 && existing[0].dataset.initialPlaceholder === 'true' &&
          JSON.stringify(readCase(existing[0])) === JSON.stringify(caseValues({profile:profiles[0]}));
        const clear = replace || blank || !existing.length;
        // Consume matches individually so intentional duplicates in the source keep their multiplicity.
        const remaining = clear ? [] : existing.map(node => JSON.stringify(readCase(node)));
        const additions = seeds.filter(seed => {
          const index = remaining.indexOf(JSON.stringify(caseValues(seed)));
          if (index < 0) return true;
          remaining.splice(index, 1);
          return false;
        });
        if (!clear && !additions.length) {
          evalNotice(`这 ${seeds.length} 道题已在列表，保留现有题目和重复次数。`);
          return;
        }
        if (additions.length + (clear ? 0 : existing.length) > 12) throw new Error('最多 12 个验收样例，请先移除不需要的样例。');
        if (clear) container.replaceChildren();
        for (const seed of additions) add(seed, source);
        if (repeats && (replace || (clear && repeatControl.value === '1'))) repeatControl.value = String(repeats);
        controls.evaluationChanged();
        evalNotice(`已${clear ? '填入' : '追加'} ${additions.length} 道题，尚未运行或保存。请核对模式和验收条件。`);
      } catch (error) { evalError(error); }
    };
    if (quality.published_version) issuePanel({document, root, api:request, scope, draft:d, reuse});
    const carried = controls.evaluation();
    const stored = quality.pending_cases;
    const feedbackItems = [...(quality.feedback?.items || [])];
    const feedbackSource = source => source.load_event_id ? '助手使用记录'
      : ({sample:'试用样例',binding:'任务使用',catalog:'目录反馈'}[source.kind] || '未记录');
    let pendingVersion = stored?.version || 0;
    const restored = carried?.value || stored?.value;
    $('#skill-eval-cases').replaceChildren();
    if (restored?.cases.length) {
      for (const row of restored.cases) {
        let origin = carried ? '保留的待运行样例，请核对当前修订。' : `已保存待测题目，来源修订 ${stored.source_revision}${stored.source_revision !== d.revision ? '；修订已变化，请核对当前模式' : ''}。`;
        if (row.feedback_id) {
          const feedback = feedbackItems.find(item => item.feedback_id === row.feedback_id);
          origin += feedback ? ` 关联${feedbackSource(feedback.source || {})}：${feedback.comment || '未填写说明'}` : ' 已关联原反馈。';
        }
        add({prompt: row.prompt, profile: row.profile, kind: row.kind === 'output' ? 'output' : 'trigger',
          expected_trigger: row.kind === 'trigger_true', feedback_id: row.feedback_id, contains: row.contains.split('\n'), excludes: row.excludes.split('\n')}, origin);
      }
    } else add(undefined, '', true);
    $('#skill-eval-form').querySelector('[name=repeats]').value = restored?.repeats || '1';
    const readEvaluation = () => ({cases: [...$('#skill-eval-cases').children].map(readCase),
      repeats: $('#skill-eval-form').querySelector('[name=repeats]').value || '1'});
    controls.setEvaluationReader(readEvaluation);
    if (stored && !carried) $('#skill-eval-state').textContent = `已恢复修订 ${stored.source_revision} 保存的待测题目；保存不代表已经运行或通过。`;
    $('#skill-save-pending').onclick = async () => {
      try {
        controls.requireSaved();
        const value = readEvaluation();
        await controls.perform(async () => {
          try {
            const saved = await request('/api/skill-pending-cases',{method:'POST',csrf:true,scope,
              body:{draft_id:d.draft_id,expected_revision:d.revision,expected_version:pendingVersion,value}});
            scope.assertCurrent();pendingVersion=saved.version;quality.pending_cases=saved;
            controls.evaluationSaved(value);
            $('#skill-eval-state').textContent = JSON.stringify(readEvaluation()) === JSON.stringify(value)
              ? '待测题目已保存，可以稍后回来继续；尚未运行，旧评测结论不适用于这些编辑。'
              : '刚才的待测题目已保存，当前仍有未保存修改。';
            await refreshFeedback();
          } catch(error) {evalError(error);}
        });
      } catch(error) {evalError(error);}
    };

    $('#skill-eval-form').oninput = controls.evaluationChanged;
    $('#skill-eval-form').onchange = controls.evaluationChanged;
    $('#skill-add-case').onclick=()=>add();
    const refreshRegression = () => {
      const fixed = quality.regression;
      $('#skill-use-regression').hidden = !fixed || d.state === "archived";
      $('#skill-clear-regression').hidden = !fixed;
      $('#skill-replace-regression').hidden = !fixed || d.state === "archived";
      const comparable = quality.evaluation?.case_fingerprint;
      $('#skill-regression-status').textContent = fixed
        ? `常用回归题：修订 ${fixed.revision} 的 ${fixed.cases.length} 题，每项重复 ${fixed.repeats} 次。仅复用题目，不继承通过结论。` +
          (comparable ? comparable === fixed.case_fingerprint ? ' 题目、断言和重复次数一致；模型比较见报告。' : ' 本次评测的题目或条件已调整，分数不直接比较。' : '')
        : d.state === "archived" ? '草稿已归档，当前没有固定的常用回归题。' : '可固定一组常用回归题，临时测试不会替换它。';
    };
    const pinRegression = async jobId => {
      try {
        const clearingRegression = jobId === null && !!quality.regression?.job_id;
        controls.requireSaved({clearingRegression});
        const body = {draft_id:d.draft_id, expected_revision:d.revision, job_id:jobId};
        if (clearingRegression) body.expected_baseline = quality.regression.job_id;
        await controls.perform(async () => {
          ++reportRequest;
          quality.regression = await request('/api/skill-regressions', {method:'POST', csrf:true, scope, body});
          scope.assertCurrent(); refreshRegression();
          // Pinning changes the comparison source, not the report or edited inputs.
          quality.comparison = jobId ? {same_report:true,regressed_cases:[]} : null;
          const comparison = root.querySelector('[data-report-comparison]');
          if(comparison) comparison.textContent = jobId ? comparisonText(quality.comparison) : '';
          const note = root.querySelector('[data-regression-note]'); if(note)note.textContent='';
          for(const summary of root.querySelectorAll('[data-report-case] > summary')) summary.textContent=summary.textContent.replace('上次通过 → 本次失败 · ','');
        });
      } catch(error) {evalError(error);}
    };
    $('#skill-pin-regression').onclick = () => {if (quality.evaluation) return pinRegression(quality.evaluation.job_id);};
    $('#skill-clear-regression').onclick = () => pinRegression(null);
    const loadFixed = replace => {
      const fixed = quality.regression;
      if (fixed) reuse(fixed.cases, `常用回归题，来源修订 ${fixed.revision}；请核对当前模式。`, fixed.repeats, replace);
    };
    $('#skill-use-regression').onclick = () => loadFixed(false);
    $('#skill-replace-regression').onclick = () => loadFixed(true);
    refreshRegression();
    $('#skill-reuse-cases').onclick=()=>{if(quality.previous_report)reuse(quality.previous_report.cases,
      `来源：修订 ${quality.previous_report.revision} 的上次评测；不继承通过结论。`, quality.previous_report.repeats);};
    $('#skill-sample-list').querySelectorAll('[data-sample-case]').forEach(button => {
      button.onclick=()=>{const sample=d.tests.find(t=>t.test_id===button.dataset.sampleCase);if(sample)reuse([{prompt:sample.prompt,profile:sample.profile}], `来源：修订 ${sample.revision} 的${profileLabel(sample.profile)}试用样例。请补上“应包含/不应包含”的内容。`);};
    });
    const renderFeedback = () => {
      if (!scope.current()) return;
      const list = $('#skill-feedback-list');
      const expanded=new Set([...list.querySelectorAll('[data-feedback-id]')].filter(n=>n.open).map(n=>n.dataset.feedbackId));
      list.replaceChildren();
      if (!feedbackItems.length) list.textContent = '暂无反馈。可在上方已保存的试用样例中反馈效果。';
      for (const feedback of feedbackItems.slice(0, 20)) {
        const source = feedback.source || {}, item = document.createElement('details');
        item.dataset.feedbackId=feedback.feedback_id;item.open=expanded.has(feedback.feedback_id);
        const summary = document.createElement('summary');
        const version = source.revision ? `修订 ${source.revision}` : feedback.version?.startsWith('draft:') ? `修订 ${feedback.version.slice(6)}` : `版本 ${feedback.version || '未记录'}`;
        const mode = feedback.profile && feedback.profile !== 'unknown' ? savedProfileLabel(feedback.profile) : '模式未记录';
        summary.textContent = `${version} · ${mode} · ${{useful:'有帮助',incorrect:'结果有误',not_applicable:'不适用'}[feedback.rating] || feedback.rating}`;
        const note = document.createElement('p'); note.textContent = `来源：${feedbackSource(source)}。${feedback.comment || '未填写说明。'}`;
        item.append(summary, note);
        const progress=feedback.progress;
        if(progress){
          const p=document.createElement('p'),latest=progress.latest_job;
          const stateLabel={queued:'排队中',running:'执行中',succeeded:'已完成',failed:'失败',canceled:'已取消'};
          p.textContent = `${progress.pending_saved ? '已保存关联待测题目。' : ''}${latest ? `最近测试：修订 ${latest.revision} · ${stateLabel[latest.state] || latest.state}。` : '尚无关联评测。'}`;
          if(latest?.state==='succeeded') p.textContent += `关联题的候选断言 ${latest.candidate.passed}/${latest.candidate.total}；人工复核 ${latest.review.problem} 项有问题、${latest.review.unreviewed} 项未复核。测试结果不代表线上已修复。`;
          item.append(p);
          if(latest){
            const open=document.createElement('button'),result=document.createElement('div');open.type='button';open.className='secondary';open.textContent='查看对应结果';
            open.onclick=async()=>{open.disabled=true;try{const job=await draftAction('jobs',{job_id:latest.job_id});scope.assertCurrent();result.innerHTML=job.result?.rows?skillReportHtml(job.result):`<p>${escapeHtml(stateLabel[job.state] || job.state)}${job.error?'：'+escapeHtml(job.error):''}。尚无完整结果。</p>`;}catch(error){if(scope.current()&&!isCancellation(error))result.textContent=error.message;}finally{if(scope.current())open.disabled=false;}};
            item.append(open,result);
          }
        }
        const sample = source.kind === 'sample' && Boolean(source.prompt);
        if (sample || source.kind === 'binding' || source.kind === 'catalog') {
          const trigger = feedback.rating === 'not_applicable';
          const seed = {prompt:sample ? source.prompt : '', profile:source.profile || feedback.profile,
            feedback_id:feedback.feedback_id, kind:trigger ? 'trigger' : 'output', ...(trigger ? {expected_trigger:false} : {})};
          const hint = trigger ? '请填写脱敏问法。默认检查“不应使用”，无需填写关键词，也可改选测试内容。'
            : '请填写脱敏问题及“应包含/不应包含”；不自动复制业务原文，反馈不会自动成为验收条件。';
          const button = document.createElement('button'); button.type='button';button.className='secondary';
          button.textContent = sample ? '转成验收样例' : '整理成脱敏验收样例';
          button.onclick = () => reuse([seed], `来源：${version} · ${mode} · ${feedbackSource(source)}。纠错说明：${feedback.comment || '未填写'} ${hint}`);
          item.append(button);
        }
        list.append(item);
      }
    };
    let feedbackRequest = 0;
    async function refreshFeedback() {
      const current = ++feedbackRequest;
      try {
        const latest = await draftAction('inspect',{draft_id:d.draft_id});
        scope.assertCurrent();if(current!==feedbackRequest)return;
        feedbackItems.splice(0,feedbackItems.length,...(latest.feedback?.items || []));renderFeedback();
        $('#skill-feedback-state').textContent = `进度更新于 ${new Date().toLocaleTimeString()}；后台任务完成后可刷新。`;
      } catch(error) {if(scope.current()&&current===feedbackRequest&&!isCancellation(error))$('#skill-feedback-state').textContent='进度暂未更新，可刷新重试；已保存的内容不受影响。';}
    }
    $('#skill-refresh-feedback').onclick = refreshFeedback;
    renderFeedback();
    $('#skill-sample-list').querySelectorAll('[data-sample-feedback]').forEach(form => {
      let saving = false;
      form.onsubmit = async event => {
        event.preventDefault();
        if (saving || !scope.current()) return;
        const sample = d.tests.find(t => t.test_id === form.dataset.sampleFeedback);
        if (!sample || sample.status !== 'reported') return;
        const rating = form.querySelector('[name=rating]').value, comment = form.querySelector('[name=comment]').value.trim();
        const status = form.querySelector('[role=status]'), button = form.querySelector('button');
        if (!comment) { status.textContent = '请用一句话说明原因。'; return; }
        saving = true; button.disabled = true;
        try {
          const saved = await draftAction('feedback', {skill_id:d.skill_id, profile:sample.profile, rating, comment, test_id:sample.test_id, version:`draft:${sample.revision}`});
          scope.assertCurrent();
          status.textContent = '反馈已保存，可在下方转成验收样例。';
          feedbackItems.unshift({...saved, rating, comment}); renderFeedback();
        } catch (error) {if(scope.current()&&!isCancellation(error))status.textContent=error.message;}
        finally {saving=false;if(scope.current())button.disabled=false;}
      };
    });
    $('#skill-eval-form').onsubmit = async e => {
      e.preventDefault();
      try {
        controls.requireSaved();
        const cases = [...$('#skill-eval-cases').children].map(n => {
          const kind = n.querySelector('[name=kind]').value;
          return {prompt:n.querySelector('[name=prompt]').value, profile:n.querySelector('[name=profile]').value,
            ...(n.dataset.feedbackId ? {feedback_id:n.dataset.feedbackId} : {}),
            kind:kind === 'output' ? 'output' : 'trigger', ...(kind === 'output' ? {} : {expected_trigger:kind === 'trigger_true'}),
            ...Object.fromEntries(['contains','excludes'].map(k => [k,n.querySelector(`[name=${k}]`).value.split('\n').map(v => v.trim()).filter(Boolean)]))};
        });
        if (!cases.length) throw new Error('请添加至少一个验收样例。');
        for (const item of cases) {
          if (!profiles.includes(item.profile)) throw new Error('请为每个样例明确选择当前修订的模式。');
          if (!item.prompt.trim()) throw new Error('请填写样例问题。');
          if (item.kind === 'output' && !item.contains.length && !item.excludes.length) throw new Error('请为回答质量样例填写至少一项应包含或不应包含的断言。');
        }
        const repeats = Number($('#skill-eval-form').querySelector('[name=repeats]').value || 1);
        const submittedEvaluation = readEvaluation();
        await controls.perform(async () => {
          try {
            updateEvaluation=null;
            const receipt=await draftAction('evaluate', {draft_id:d.draft_id, expected_revision:d.revision, cases, repeats, request_key:crypto.randomUUID()});
            scope.assertCurrent();
            controls.evaluationSaved(submittedEvaluation);
            evalNotice(`修订 ${d.revision} 的评测已排队；完成后在后台任务中查看本次报告。`);
            const open=$('#skill-eval-open-job');open.hidden=false;open.textContent='查看本次后台任务';
            open.onclick=()=>{if(scope.current())openBackgroundJob(receipt.job_id);};
            const panel=$('#skill-background-jobs');if(panel)panel.open=true;
            let previousState='queued';
            updateEvaluation=async items=>{
              if(!scope.current())return;
              const job=items.find(item=>item.job_id===receipt.job_id);
              if(!job||job.state===previousState)return;
              previousState=job.state;
              const message={queued:`修订 ${d.revision} 的评测已排队。`,running:`正在评测修订 ${d.revision}，可继续编辑待测题目。`,
                succeeded:`修订 ${d.revision} 的评测已完成，可查看本次报告；完成不代表通过。`,
                failed:`修订 ${d.revision} 的评测失败：${job.error||'请查看本次后台任务。'}`,canceled:`修订 ${d.revision} 的本次评测已取消。`}[job.state];
              if(message)evalNotice(message,'#skill-eval-state',job.state==='failed'?'alert':'status',false);
              if (job.state === 'succeeded') {
                open.textContent = '复核这次结果';
                open.onclick = () => refreshReport(receipt.job_id);
                if (!quality.evaluation) await refreshReport(receipt.job_id, true);
              } else {
                open.textContent='查看本次后台任务';
                open.onclick=()=>{if(scope.current())openBackgroundJob(receipt.job_id);};
              }
            };
          } catch(error) { evalError(error); return; }
          try { await refreshSkillJobs(); await refreshFeedback(); }
          catch(error) {if(scope.current()&&!isCancellation(error))evalNotice('评测已排队；任务列表暂未刷新，可稍后手动刷新。');}
        });
      } catch(err) { evalError(err); }
    };
    controls.refreshState();
    $('#skill-standard-export').onclick=async()=>{try{const pack=await draftAction('export_standard',{draft_id:d.draft_id});downloadJson(pack, "skill-files.json", scope);evalNotice('文件包已开始下载。','#skill-standard-export-state');}catch(e){evalError(e,'#skill-standard-export-state');}};
  }

  function addSkillFeedback(card,item) {
    const scope = getScope();
    const draftAction = draftActions(scope);
    const eligible = profile => Object.hasOwn(item.profiles, profile) && !item.profiles[profile].missing?.length && (item.profiles[profile].available !== false || item.profiles[profile].needs_source);
    const details=document.createElement('details');details.innerHTML=`<summary>反馈此版本的效果</summary><p>版本 ${escapeHtml(item.version)} · 反馈仅用于改进方法</p><label>本次使用的模式<select name="profile" required><option value="">请选择具体模式</option>${Object.keys(item.profiles).map(profile=>`<option value="${escapeHtml(profile)}" ${eligible(profile)?'':'disabled'}>${escapeHtml(profileLabel(profile))}（${escapeHtml(profile)}）${eligible(profile)?'':' · 当前不可用'}</option>`).join('')}</select></label><label>效果评价<select name="rating"><option value="useful">有帮助</option><option value="incorrect">结果有误</option><option value="not_applicable">不适用</option></select></label><textarea aria-label="纠正说明" maxlength="1000" placeholder="哪里需要改进？"></textarea><button type="button" class="secondary">保存反馈</button><p role="status"></p>`;
    let saving = false;
    details.querySelector('button').onclick=async()=>{
      if (saving || !scope.current()) return;
      const profile=details.querySelector('[name=profile]').value;
      const status=details.querySelector('[role=status]'),button=details.querySelector('button');
      if(!eligible(profile)){status.textContent='请选择本次使用的具体可用模式。';return;}
      saving=true;button.disabled=true;
      try{
        await draftAction('feedback',{skill_id:item.id,version:item.version,profile,rating:details.querySelector('[name=rating]').value,comment:details.querySelector('textarea').value});
        scope.assertCurrent();
        status.textContent='已保存私密反馈。';
        if (issues) {
          status.textContent += ' 若是其他作者共享给你的助手，可在下方预览要共享的分类。';
          issues.open = false;
        }
      }
      catch(e){if(scope.current()&&!isCancellation(e))status.textContent=e.message;}
      finally{saving=false;if(scope.current())button.disabled=false;}
    };
    card.append(details);
    const issues = item.id.startsWith('usr-') && issuePanel({document, root:card, api:request, scope, skillId:item.id});
  }

  return { loadSkillDrafts, syncSkillSources: () => checkTurns?.(), showSkillDraft, refreshSkillJobs, addSkillFeedback, canLeaveSkillEditor: leaveGuard.request, canAutoReloadSkillEditor: leaveGuard.canAutoReload };
}

import {isCancellation} from "./workspace_lifecycle.mjs";
import {profileLabel, skillCatalogModes} from "./workspace_skills.mjs";

const examples = new Map([
  ["log-review", "总结我上周的工作日志，分开展示成果和待办。"],
  ["issue-tracking", "从我的本月日志追踪接口联调进度，列出时间线和待确认项。"],
  ["similar-cases", "查找以往接口超时的类似案例，列出当时的处理方法。"],
  ["oa-work-log", "根据昨天的 OA 已办和已发预览工作日志草稿。"],
  ["oa-pending", "查询我的 OA 待办"],
]);

const sharedExamples = new Map([
  ["oa-work-log", examples.get("oa-work-log")],
  ["oa-pending", examples.get("oa-pending")],
  ["log-review", "请总结人员编号____今天的工作日志，分点列出。"],
  ["issue-tracking", "从人员编号____今天的工作日志中追踪接口联调进展。"],
  ["similar-cases", "在人员编号____今天的工作日志中查找接口超时的相似案例。"],
]);

const oneTurnOnly = choice => ["oa-pending", "oa-work-log"].includes(choice?.skill_id);

export function skillChoiceBinding(choice) {
  if (choice.disabled === true) return {disabled:true};
  const {skill_id, version, profile, source_id} = choice;
  return {skill_id, version, ...(profile ? {profile} : {}), ...(source_id ? {source_id} : {})};
}

function available(item) {
  return item.assigned !== false && item.status !== "disabled" && skillCatalogModes(item.profiles).some(mode => mode.usable);
}

const isShared = state => Boolean(state.conversation?.activeId || state.conversation?.capabilities?.unified);

async function readCatalog(api, scope, state, usage = false) {
  const shared = isShared(state);
  const result = await api(shared ? "/api/skills?shared=1" + (usage ? "&usage=1" : "") : "/api/skills", {scope});
  scope.assertCurrent();
  if (!shared) return result;
  // The server narrows the execution profiles. The picker never accepts drafts
  // or local trial bindings in place of an assigned catalog version.
  return {...result, items:result.items.filter(item =>
    item.assigned === true && ["enabled", "trial"].includes(item.status) && available(item))};
}

function choiceFor(item) {
  const modes = skillCatalogModes(item.profiles).filter(mode => mode.usable);
  const choice = {skill_id:item.id, version:item.version};
  if (modes.length === 1) choice.profile = modes[0].id;
  return choice;
}

function matchesChoice(item, choice) {
  if (!item || item.version !== choice.version || !available(item)) return false;
  if (!choice.profile) return !choice.source_id;
  const mode = skillCatalogModes(item.profiles).find(entry => entry.id === choice.profile);
  return mode?.usable && (!choice.source_id || item.profiles[choice.profile].sources?.includes(choice.source_id));
}

// Loading events come from the account ledger independently of chat history.
// Join only to the current catalog so a revoked name never resurfaces here.
export function skillDirectory(items, events, query = "", filter = "all", shared = false) {
  const counts = new Map();
  for (const event of events) {
    if (event.status !== "succeeded") continue;
    const usage = counts.get(event.skill_id) || {count:0, reads:0, empty:0, partial:0, pages:0, finished:0, last:event.created_at || ""};
    usage.count++;
    usage.reads += event.completed_reads || 0;
    usage.empty += event.empty_reads || 0;
    usage.partial += event.partial_reads || 0;
    usage.pages += event.page_only_reads || 0;
    usage.finished += event.finished_tasks || 0;
    counts.set(event.skill_id, usage);
  }
  const term = query.trim().toLowerCase();
  const rows = [];
  for (const item of items) {
    const usage = counts.get(item.id);
    if (item.assigned === false || (filter !== "all" && !available(item))) continue;
    if (filter === "recent" && !usage) continue;
    if (filter === "frequent" && !(usage?.count >= 2)) continue;
    const modes = skillCatalogModes(item.profiles);
    let example = (shared ? sharedExamples : examples).get(item.id);
    if (item.id === "oa-work-log" && !modes.some(m => m.id === "preview" && m.usable)) {
      example = "请根据昨天的 OA 已办和已发准备填写工作日志，先核对，不提交。";
    }
    const extra = shared && item.id === "log-review" && modes.some(m => m.usable && m.id === "review") ? [
      "请根据来源____中人员编号____上周的工作日志生成周报草稿。",
      "请核对来源____中人员编号____上周的工作日志，补查本周日志核对后续。",
    ] : [];
    const searchable = [item.name, item.id, item.description, item.selection?.use_when, example, ...extra, ...modes.map(m => m.text)];
    if (term && !searchable.join(" ").toLowerCase().includes(term)) continue;
    rows.push({item, example, extra, modes, usage, usable:available(item)});
  }
  return rows.sort((a,b) => {
    if (filter === "all") return Number(b.usable) - Number(a.usable);
    if (filter === "frequent" && a.usage.count !== b.usage.count) return b.usage.count - a.usage.count;
    return b.usage.last.localeCompare(a.usage.last);
  });
}

export function createSkillPicker({document, $, state, api, getScope, toast, savePreference}) {
  const open = $("#composer-skill-open");
  const options = $("#composer-skill-options");
  const assistant = $("#composer-skill");
  const mode = $("#composer-skill-mode");
  const source = $("#composer-skill-source");
  const notice = $("#composer-skill-notice");
  const preference = $("#composer-skill-default");
  let items = [], names = {};
  let loading = null;

  function option(value, label, disabled = false) {
    const node = document.createElement("option");
    node.textContent = label;
    node.value = value;
    node.disabled = disabled;
    return node;
  }

  function clear() {
    loading?.dispose();
    loading = null;
    state.composerSkillChoice = null;
    open.hidden = false;
    open.setAttribute("aria-expanded", "false");
    options.hidden = true;
    preference.hidden = true;
    notice.textContent = "";
    for (const select of [assistant, mode, source]) select.replaceChildren();
    items = [];
    names = {};
  }

  function display() {
    const choice = state.composerSkillChoice;
    const current = state.conversation?.conversations.find(row => row.id === state.conversation.activeId);
    const saved = current?.skillChoice;
    const item = choice?.skill_id && items.find(i => i.id === choice.skill_id && i.version === choice.version);
    const modes = item ? skillCatalogModes(item.profiles) : [];
    const eligible = modes.filter(m => m.usable);
    const active = choice?.profile || "";
    const sources = active && item && Object.hasOwn(item.profiles, active) ? item.profiles[active].sources || [] : [];
    const valid = !choice || choice.disabled || matchesChoice(item, choice);
    open.hidden = true;
    open.setAttribute("aria-expanded", "true");
    options.hidden = false;
    assistant.replaceChildren(option("", saved ? "沿用会话设置" : "自动匹配"), option("-", "本轮不用助手"));
    for (const candidate of items) {
      const duplicate = items.some(other => other.id !== candidate.id && other.name === candidate.name);
      const label = duplicate ? candidate.name + " · " + candidate.id : candidate.name;
      assistant.append(option(candidate.id, label + (current && candidate.status === "trial" ? " · 试用版" : ""), !available(candidate)));
    }
    if (choice?.skill_id && !item) assistant.append(option("!", loading ? "正在核对原选择" : "原选择已变更", true));
    assistant.value = choice?.disabled ? "-" : choice?.skill_id && !item ? "!" : item?.id || "";
    mode.hidden = !item || (eligible.length === 1 && active === eligible[0].id);
    mode.replaceChildren(option("", "按提问选择模式"));
    for (const entry of modes) mode.append(option(entry.id, profileLabel(entry.id, item.profiles[entry.id].conversation_mode), !entry.usable));
    mode.value = active;
    source.hidden = !sources.length;
    source.replaceChildren(option("", "按提问确认来源"));
    for (const id of sources) source.append(option(id, Object.hasOwn(names, id) ? names[id] : id));
    source.value = choice?.source_id || "";
    preference.hidden = Boolean(state.conversation?.create) || !current || !valid || Boolean(loading) || !(choice || saved) || oneTurnOnly(choice);
    preference.textContent = !choice ? "恢复会话自动匹配"
      : choice.disabled ? "关闭会话自动匹配" : "设为会话默认";
    if (!valid) notice.textContent = "原助手版本、模式或来源已变化，请重新选择。";
    else if (item) {
      const label = !mode.hidden || !active ? "" : " · " + profileLabel(active, item.profiles[active]?.conversation_mode);
      const hint = item.id === "oa-pending" ? "。先查询我的 OA 待办，从原清单选定事项后再到可信卡核对。"
        : item.id === "oa-work-log" && active === "preview" ? "。仅预览草稿，正文请在原任务中核对。"
        : item.id === "oa-work-log" ? "。填写前先核对当天已有的日志和草稿，提交须在可信卡中单独授权。"
        : current && sources.length ? "。查询日志请写明人员编号和日期。查自然周时请在本轮选定来源或在问题中点名来源。" : "";
      notice.textContent = "仅本轮 · " + item.version + label + hint;
    } else if (!choice && saved?.disabled) {
      notice.textContent = "已关闭会话自动匹配，可单独选择本轮助手。";
    } else if (!choice && saved?.unavailable) {
      notice.textContent = "默认助手不可用，请重新选择或恢复自动匹配。";
    } else if (!choice && saved?.skill_id) {
      const match = items.find(entry => entry.id === saved.skill_id);
      notice.textContent = matchesChoice(match, saved)
        ? "会话默认 · " + match.name : "默认助手不可用，请重新选择或恢复自动匹配。";
    } else if (current && !choice && !items.length) {
      notice.textContent = "暂无可在共享会话使用的助手。";
    } else notice.textContent = "";
    return Boolean(valid);
  }

  function choose(item, catalog) {
    clear();
    items = catalog.items;
    names = catalog.source_names || {};
    state.composerSkillChoice = choiceFor(item);
    display();
  }

  async function expand(choice = null) {
    clear();
    state.composerSkillChoice = choice;
    const scope = getScope().replace("skill-picker");
    loading = scope;
    display();
    notice.textContent = "正在读取可用助手…";
    try {
      const catalog = await readCatalog(api, scope, state);
      scope.assertCurrent();
      items = catalog.items;
      names = catalog.source_names || {};
      loading = null;
      display();
    } catch (error) {
      if (scope.current() && !isCancellation(error)) notice.textContent = "助手目录无法加载，请取消后再试。";
    } finally {
      if (scope.current()) loading = null;
    }
  }

  function bind() {
    open.addEventListener("click", () => expand());
    preference.addEventListener("click", async () => {
      if (preference.hidden || loading || state.conversation?.create || !state.conversation?.activeId || !ready() || oneTurnOnly(state.composerSkillChoice)) return;
      const choice = state.composerSkillChoice;
      if (await savePreference(choice ? skillChoiceBinding(choice) : null)) {
        clear();
        $("#chat-form textarea[name='message']").focus();
      }
    });
    $("#composer-skill-cancel").addEventListener("click", () => {
      clear();
      $("#chat-form textarea[name='message']").focus();
    });
    assistant.addEventListener("change", () => {
      const item = items.find(i => i.id === assistant.value);
      state.composerSkillChoice = item ? choiceFor(item)
        : assistant.value === "-" ? {disabled:true} : null;
      display();
    });
    mode.addEventListener("change", () => {
      const {skill_id, version} = state.composerSkillChoice;
      state.composerSkillChoice = {skill_id, version, ...(mode.value ? {profile:mode.value} : {})};
      display();
    });
    source.addEventListener("change", () => {
      const choice = {...state.composerSkillChoice};
      if (source.value) choice.source_id = source.value;
      else delete choice.source_id;
      state.composerSkillChoice = choice;
      display();
    });
  }

  function ready() {
    if (!state.composerSkillChoice || state.composerSkillChoice.disabled) return true;
    if (loading) {
      toast("正在核对当前助手，请稍后发送。", true);
      return false;
    }
    return display();
  }
  function refresh() {
    if (!options.hidden && !loading) display();
  }
  return {bind, choose, clear, expand, ready, refresh};
}

export function createSkillLibrary({document, $, state, api, getScope, selectSkill, addSkillFeedback, loadSkillDrafts, emptyState, personalMethods}) {
  const list = $("#skill-list");
  const search = $("#skill-search");
  const order = $("#skill-order");
  const sectionButtons = $("#skill-sections").querySelectorAll("button");
  let catalog = null;
  let draftsLoaded = false;

  function show(section) {
    $("#skill-catalog").hidden = section !== "use";
    $("#skill-authoring").hidden = section === "use";
    $("#skill-authoring").dataset.section = section;
    for (const button of sectionButtons) {
      const active = button.dataset.section === section;
      button.setAttribute("aria-pressed", String(active));
      button.classList.toggle("active", active);
    }
  }

  function reset() {
    catalog = null;
    draftsLoaded = false;
    personalMethods?.reset();
    order.value = "all";
    search.value = "";
    $("#skill-authoring").replaceChildren();
    list.replaceChildren();
    show("use");
  }

  function element(tag, label) {
    const node = document.createElement(tag);
    node.textContent = label;
    return node;
  }

  function render() {
    personalMethods?.render();
    if (!catalog) return;
    list.replaceChildren();
    const rows = skillDirectory(catalog.items, state.recentSkillEvents, search.value, order.value,
      isShared(state));
    if (!rows.length) {
      const message = !catalog.items.length && isShared(state) ? "暂无可在共享会话使用的助手。"
        : !catalog.items.length ? "尚未分配业务助手，请联系管理员配置。原有查询仍可在对话中使用。"
        : search.value.trim() ? "没有匹配的业务助手，请尝试其他关键词。"
        : order.value === "frequent" ? "最近的记录中还没有使用两次及以上的助手。" : "暂无最近使用的助手。";
      list.append(emptyState(message));
    }
    for (const {item, example, extra, modes, usage, usable} of rows) {
      const card = document.createElement("article");
      card.className = "skill-card";
      const status = item.status === "disabled" ? "已停用" : !usable ? "当前不可用" : item.status === "trial" ? "试用 · 结果请结合来源核对" : "可用";
      let recent = usage ? " · 近期加载 " + usage.count + " 次" : "";
      if (usage?.reads) recent += " · 完整读取 " + usage.reads + " 次";
      if (usage?.empty) recent += " · 查完无记录 " + usage.empty + " 次";
      if (usage?.partial) recent += " · 未读全或未核实 " + usage.partial + " 次";
      if (usage?.pages) recent += " · 仅有末页记录 " + usage.pages + " 次";
      if (usage?.finished) recent += " · 办理任务成功 " + usage.finished + " 个";
      card.append(element("h3", item.name), element("p", item.description), element("p", status + recent));
      if (modes.length > 1 || modes.some(mode => mode.show)) {
        const modesList = document.createElement("ul");
        for (const mode of modes) modesList.append(element("li", mode.text));
        card.append(modesList);
      }
      const use = element("button", "使用此助手");
      use.type = "button";
      use.className = "secondary";
      use.disabled = !usable;
      const current = catalog;
      use.addEventListener("click", () => selectSkill(item, current));
      card.append(use);
      for (const question of (example && usable ? [example, ...extra] : [])) {
        const prompt = element("button", "试试问法 · " + question);
        prompt.type = "button";
        prompt.className = "skill-example";
        prompt.addEventListener("click", () => selectSkill(item, current, question));
        card.append(prompt);
      }
      addSkillFeedback(card, item);
      list.append(card);
    }
  }

  async function load() {
    const scope = getScope().replace("skills-list");
    catalog = null;
    list.textContent = "正在加载助手…";
    $("#skill-library-scope").textContent = isShared(state)
      ? "OA 办理和工作日志助手仅供本轮选择。可在共享会话中续办原任务，提交前需本人核对和授权。"
      : "选择助手后描述需求，业务操作仍按你的权限执行。";
    personalMethods?.load();
    try {
      const shared = isShared(state);
      const [result, history] = await Promise.all([
        readCatalog(api, scope, state, true),
        shared ? null : api("/api/skills/history", {scope}).catch(() => null),
      ]);
      scope.assertCurrent();
      const recent = shared ? result.recent_usage : history?.items;
      state.recentSkillEvents = recent || [];
      if (!recent) $("#skill-library-scope").textContent += " 近期使用记录暂时无法加载。";
      catalog = result;
      render();
    } catch (error) {
      if (scope.current() && !isCancellation(error)) list.textContent = "业务助手暂时无法加载，请稍后刷新。";
    }
  }

  function bind() {
    search.addEventListener("input", render);
    order.addEventListener("change", render);
    for (const button of sectionButtons) button.addEventListener("click", () => {
      const section = button.dataset.section;
      show(section);
      if (section === "use") {
        render();
        personalMethods?.load();
      }
      else if (!draftsLoaded) {
        draftsLoaded = true;
        loadSkillDrafts();
      }
    });
    $("#refresh-skills").addEventListener("click", () => {
      if ($("#skill-catalog").hidden) return loadSkillDrafts();
      return load();
    });
  }

  return {bind, reset, load, showManager:() => show("manage")};
}

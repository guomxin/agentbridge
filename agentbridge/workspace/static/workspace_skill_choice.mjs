import {isCancellation} from "./workspace_lifecycle.mjs";
import {profileLabel, skillCatalogModes} from "./workspace_skills.mjs";

const examples = new Map([
  ["log-review", "总结我上周的工作日志，分开展示成果和待办。"],
  ["issue-tracking", "从我的本月日志追踪接口联调进度，列出时间线和待确认项。"],
  ["similar-cases", "查找以往接口超时的类似案例，列出当时的处理方法。"],
  ["oa-work-log", "根据昨天的已办和已发预览工作日志草稿。"],
  ["oa-pending", "核对第一条待办的办理依据，先让我确认。"],
]);

export function skillChoiceBinding(choice) {
  if (choice.disabled === true) return {disabled:true};
  const {skill_id, version, profile, source_id} = choice;
  return {skill_id, version, ...(profile ? {profile} : {}), ...(source_id ? {source_id} : {})};
}

function available(item) {
  return item.assigned !== false && item.status !== "disabled" && skillCatalogModes(item.profiles).some(mode => mode.usable);
}

function choiceFor(item) {
  const modes = skillCatalogModes(item.profiles).filter(mode => mode.usable);
  const choice = {skill_id:item.id, version:item.version};
  if (modes.length === 1) choice.profile = modes[0].id;
  return choice;
}

// The account's last 50 loading events are already read for the chat timeline.
// Join only to the current catalog so a revoked name never resurfaces here.
export function skillDirectory(items, events, query = "", filter = "all") {
  const counts = new Map();
  for (const event of events) {
    if (event.status !== "succeeded") continue;
    const usage = counts.get(event.skill_id) || {count:0, last:event.created_at || ""};
    usage.count++;
    counts.set(event.skill_id, usage);
  }
  const term = query.trim().toLowerCase();
  const rows = [];
  for (const item of items) {
    const usage = counts.get(item.id);
    if (item.assigned === false || (filter !== "all" && !available(item))) continue;
    if (filter === "recent" && !usage) continue;
    if (filter === "frequent" && !(usage?.count >= 2)) continue;
    const example = examples.get(item.id);
    const modes = skillCatalogModes(item.profiles);
    const searchable = [item.name, item.id, item.description, item.selection?.use_when, example, ...modes.map(m => m.text)];
    if (term && !searchable.join(" ").toLowerCase().includes(term)) continue;
    rows.push({item, example, modes, usage, usable:available(item)});
  }
  return rows.sort((a,b) => {
    if (filter === "all") return Number(b.usable) - Number(a.usable);
    if (filter === "frequent" && a.usage.count !== b.usage.count) return b.usage.count - a.usage.count;
    return b.usage.last.localeCompare(a.usage.last);
  });
}

export function createSkillPicker({document, $, state, api, getScope, toast}) {
  const open = $("#composer-skill-open");
  const options = $("#composer-skill-options");
  const assistant = $("#composer-skill");
  const mode = $("#composer-skill-mode");
  const source = $("#composer-skill-source");
  const notice = $("#composer-skill-notice");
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
    notice.textContent = "";
    for (const select of [assistant, mode, source]) select.replaceChildren();
    items = [];
    names = {};
  }

  function display() {
    const choice = state.composerSkillChoice;
    const item = choice?.skill_id && items.find(i => i.id === choice.skill_id && i.version === choice.version);
    const modes = item ? skillCatalogModes(item.profiles) : [];
    const eligible = modes.filter(m => m.usable);
    const active = choice?.profile || "";
    const sources = active && item && Object.hasOwn(item.profiles, active) ? item.profiles[active].sources || [] : [];
    const valid = !choice || choice.disabled || (item && available(item)
      && (!choice.profile || eligible.some(m => m.id === choice.profile))
      && (!choice.source_id || sources.includes(choice.source_id)));
    open.hidden = true;
    open.setAttribute("aria-expanded", "true");
    options.hidden = false;
    assistant.replaceChildren(option("", "自动匹配"), option("-", "本轮不用助手"));
    for (const candidate of items) {
      const duplicate = items.some(other => other.id !== candidate.id && other.name === candidate.name);
      const label = duplicate ? candidate.name + " · " + candidate.id : candidate.name;
      assistant.append(option(candidate.id, label, !available(candidate)));
    }
    if (choice?.skill_id && !item) assistant.append(option("!", loading ? "正在核对原选择" : "原选择已变更", true));
    assistant.value = choice?.disabled ? "-" : choice?.skill_id && !item ? "!" : item?.id || "";
    mode.hidden = !item || (eligible.length === 1 && active === eligible[0].id);
    mode.replaceChildren(option("", "按提问选择模式"));
    for (const entry of modes) mode.append(option(entry.id, profileLabel(entry.id), !entry.usable));
    mode.value = active;
    source.hidden = !sources.length;
    source.replaceChildren(option("", "按提问确认来源"));
    for (const id of sources) source.append(option(id, Object.hasOwn(names, id) ? names[id] : id));
    source.value = choice?.source_id || "";
    if (!valid) notice.textContent = "原助手版本、模式或来源已变化，请重新选择。";
    else if (item) {
      const label = !mode.hidden || !active ? "" : " · " + profileLabel(active);
      notice.textContent = "仅本轮 · " + item.version + label;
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
      const catalog = await api("/api/skills", {scope});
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
  return {bind, choose, clear, expand, ready};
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
    const rows = skillDirectory(catalog.items, state.recentSkillEvents, search.value, order.value);
    if (!rows.length) {
      const message = !catalog.items.length ? "尚未分配业务助手，请联系管理员配置。原有查询仍可在对话中使用。"
        : search.value.trim() ? "没有匹配的业务助手，请尝试其他关键词。"
        : order.value === "frequent" ? "最近的记录中还没有使用两次及以上的助手。" : "暂无最近使用的助手。";
      list.append(emptyState(message));
    }
    for (const {item, example, modes, usage, usable} of rows) {
      const card = document.createElement("article");
      card.className = "skill-card";
      const status = item.status === "disabled" ? "已停用" : !usable ? "当前不可用" : item.status === "trial" ? "试用 · 结果请结合来源核对" : "可用";
      const recent = usage ? " · 近期加载 " + usage.count + " 次" : "";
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
      if (example && usable) {
        const prompt = element("button", "试试问法 · " + example);
        prompt.type = "button";
        prompt.className = "skill-example";
        prompt.addEventListener("click", () => selectSkill(item, current, example));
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
    personalMethods?.load();
    try {
      const result = await api("/api/skills", {scope});
      scope.assertCurrent();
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
      if (section === "use") { render(); personalMethods?.load(); }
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

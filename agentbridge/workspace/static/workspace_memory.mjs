// All text comes from the authenticated central projection. No local storage.
const audiences = {web:"仅网页", telegram:"仅 Telegram 私聊", both:"网页和 Telegram 私聊"};
const labels = {active:"生效中", proposed:"待确认", paused:"已暂停", expired:"已到期",
  expiredProposal:"建议已过期", unavailable:"来源不可用"};
const proposal = item => ["proposed","expiredProposal"].includes(item.state);
const tabs = {settings:"我的设置", project:"项目记忆", proposed:"待确认"};

export function createMemory({document, $, state, api, getScope, refresh}) {
  const hasPrivate = () => state.conversation?.endpoints?.some(e=>e.channel==="telegram");
  const open = $("#memory-open"), panel = $("#memory-panel");
  const content = $("#memory-content"), status = $("#memory-status");
  const notice = $("#memory-confirm");
  let data, tab = "settings", busy = false, generation = 0;
  const make = (tag, text = "", className = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
  };
  const button = (name, click, style="secondary") => {
    const b = make("button", name, style);
    b.type = "button";
    b.addEventListener("click", click);
    return b;
  };
  const select = (label, choices, first) => {
    const node = make("select");
    node.setAttribute("aria-label",label);
    for (const [value,label] of Object.entries(choices)) {
      const o = make("option",label);
      o.value = value;
      node.append(o);
    }
    node.value = first ?? Object.keys(choices)[0] ?? "";
    return node;
  };
  const named = (text,control) => {
    const wrap = make("label");
    wrap.append(make("span",text),control);
    return wrap;
  };
  const projectName = id => {
    const item = data.projects.find(p => p.id === id);
    return item ? item.label + " · " + item.id.slice(-5) : "项目已失效";
  };
  const scopeName = (kind, id) => kind === "account" ? "本人所有共享会话" :
    kind === "project" ? projectName(id) + " 的关联会话" : "仅会话「" + (data.conversations[id] || "未选择") + "」";
  function reset() {
    generation++;
    busy = false;
    data = null;
    content.inert = false;
    content.replaceChildren();
    notice.replaceChildren();
    notice.hidden = true;
    status.textContent = "";
    if (panel.open) panel.close();
  }
  function sync() {
    open.hidden = $("#conversation-open").hidden && !state.conversation?.capabilities?.directory;
    open.disabled = state.hostChanging || state.conversationBlocked;
    const current = state.conversation;
    open.textContent = "记忆与偏好" + (current?.memoryPending ? " · 待确认" : "");
    if (data && !data.blocked && data.conversationId !== current?.activeId) reset();
  }
  async function request(operation="list", payload) {
    if (busy || !state.conversation || state.conversationBlocked) return;
    const scope=getScope();
    const seq=++generation;
    const {activeId,revision}=state.conversation;
    const body={action:"memory", operation, expectedRevision:revision, conversationId:activeId};
    if (payload) Object.assign(body,{data:payload,memoryRevision:data.revision,requestId:crypto.randomUUID()});
    busy=true;
    content.inert=true;
    notice.hidden=true;
    status.textContent = payload ? "正在保存…" : "正在核对设置…";
    try {
      const result=await api("/api/conversations",{scope,method:"POST",csrf:true,body,timeoutMs:12000});
      scope.assertCurrent();
      if (seq!==generation || !panel.open) return;
      if (state.conversation?.activeId!==activeId || state.conversation.revision!==revision ||
          !Number.isSafeInteger(result?.revision) || !Array.isArray(result?.items)) throw new Error();
      data=result;
      if (operation==="list" && data.items.some(m=>m.state==="proposed")) tab="proposed";
      status.textContent = payload ? "已保存" : "";
      render();
      if (payload) await refresh();
    } catch {
      if (scope.current() && seq===generation) {
        status.textContent="未能确认更改，设置或来源可能已变化。请重新读取后核对。";
        content.replaceChildren(button("重新读取",()=>request()));
      }
    } finally {
      if (seq===generation) { busy=false; content.inert=false; }
    }
  }
  function review(message, action, payload, label="确认保存") {
    notice.replaceChildren(make("p",message),button(label,()=>request(action,payload),"primary"),
      button("返回修改",()=>{ notice.hidden=true; content.inert=false; }));
    content.inert=true;
    status.textContent="";
    notice.hidden=false;
    notice.scrollIntoView?.({block:"nearest"});
    notice.querySelector?.("button")?.focus();
  }
  function editor(parent, item) {
    const proposed=item?.state==="proposed";
    const project=tab==="project";
    const field = select("用途",Object.fromEntries(Object.entries(data.fields)
      .filter(([key,f])=>item ? key===item.field : project===f.project)
      .map(([key,f])=>[key,f.label])),item?.field);
    field.disabled=!!item;
    let value;
    const box=make("div","","memory-fields");
    const valueSlot=make("div");
    const change=()=>{
      value=select("内容",data.fields[field.value].choices,item?.value);
      value.disabled=!!proposed;
      valueSlot.replaceChildren(named("内容",value));
    };
    field.addEventListener("change",change);
    change();
    const scopes={conversation:"仅本会话",account:"本人所有共享会话"};
    if (!data.conversationId) delete scopes.conversation;
    if (data.currentProject) scopes.project="本项目的关联会话";
    const target=select("范围",scopes,project ? "project" : undefined);
    const audience=select("可用入口",hasPrivate() ? audiences : {web:audiences.web},
      hasPrivate() ? item?.audience || "both" : "web");
    const days=select("有效期",Object.fromEntries(data.days.map(d=>[d,d+" 天"])), "30");
    box.append(named("用途",field),valueSlot);
    if (!item && !project) box.append(named("会话范围",target));
    if (hasPrivate()) box.append(named("可用入口",audience));
    box.append(named("有效期",days));
    parent.append(box,button(proposed ? "核对建议" : item ? "修改或续期" : "核对新设置",()=>{
      const f=data.fields[field.value];
      const audienceId=audience.value;
      const kind=item?.scope || target.value;
      const id=item?.target ?? (kind==="project" ? data.currentProject : data.conversationId);
      const usage=f.card ? "仅供中央生成核对卡草稿，不能授权或提交。" :
        "处理相关问题时，所选宿主的模型可收到这条设置。";
      const details={value:value.value,audience:audienceId,days:Number(days.value)};
      const old=data.items.find(m=>m.id!==item?.id && ["active","paused","expired"].includes(m.state) &&
          m.field===field.value && m.scope===kind && m.target===(kind==="account"?"":id));
      if (old && !item) { status.textContent="已有同用途设置，请编辑原条目。"; return; }
      const prefix=old ? "将替换原值「"+f.choices[old.value]+"」。\n" : "";
      review(prefix+f.label+" · "+f.choices[value.value]+"\n"+scopeName(kind,id)+"，"+audiences[audienceId]+
        "，自确认起 "+days.value+" 天。\n"+usage+(data.reading?"":" 当前已停读，开启读取后才生效。"),
        proposed?"confirm":item?"edit":"save",item?{id:item.id,...details}:{scope:kind,field:field.value,...details});
    },"primary"));
  }
  function entry(item) {
    const row=make("article");
    if (item.state!=="unavailable") {
      const f=data.fields[item.field];
      row.append(make("strong",f.label+" · "+f.choices[item.value]),make("span",labels[item.state],"memory-badge"));
      const origin=item.origin;
      const text=origin.type==="manual"?"本人手动设置":
        "来自「"+origin.title+"」第 "+origin.seq+" 条消息\n"+origin.excerpt;
      row.append(make("p",scopeName(item.scope,item.target)+" · "+audiences[item.audience]+" · "+
        new Date(item.expires*1000).toLocaleDateString("zh-CN")+" 到期\n"+text));
      if (item.state==="active") row.append(button("暂停",()=>request("pause",{id:item.id})));
      if (item.state==="expiredProposal") {
        if (data.writing) row.append(button("重新提出",()=>
          review("重新提出后仍需本人确认，旧建议将失效。","repropose",{id:item.id},"确认重新提出")));
      } else if (data.writing) {
        const details=make("details");
        details.append(make("summary",item.state==="proposed"?"选择使用范围并确认":"编辑、恢复或续期"));
        editor(details,item);
        row.append(details);
      }
    } else row.append(make("strong","来源已不可用"));
    row.append(button(item.state==="proposed"?"拒绝建议":"删除",()=>
      review("删除后不能恢复。引用这条记忆的旧回复也将停止显示，已送达的内容无法收回。",
        "delete",{id:item.id},"确认删除")));
    content.append(row);
  }
  function projectPanel() {
    const current=data.currentProject;
    const project=make("section","","memory-project");
    project.append(make("strong",current ? "当前项目 · "+projectName(current) : "当前会话未关联项目"));
    if (current) project.append(button("解除关联",()=>review("本会话将停用此项目的记忆，并撤销由此会话产生的项目建议和记忆。","detach",{},"解除关联")));
    if (data.projects.length) {
      const menu=select("要管理的项目",Object.fromEntries(data.projects.map(p=>[p.id,projectName(p.id)])),current);
      project.append(named("已有项目",menu));
      if (data.conversationId && data.writing) project.append(button("关联本会话",()=>
        review("将当前会话关联到「"+projectName(menu.value)+"」。更换项目会撤销原来由本会话产生的项目记忆。","attach",{id:menu.value},"确认关联")));
      project.append(button("删除项目",()=>review("删除「"+projectName(menu.value)+"」的全部关联及其记忆。此操作不可恢复。","deleteProject",{id:menu.value},"确认删除项目")));
    }
    if (data.conversationId && data.writing) {
      const name=make("input");
      name.type="text";
      name.maxLength=32;
      name.placeholder="仅用于区分项目，不传给模型";
      project.append(named("新项目名称",name),button("创建并关联",()=>{
        if (!name.value.trim()) return name.focus();
        review("为当前会话新建项目「"+name.value.trim()+"」。同名项目分别管理。"+
          (current?"更换项目会撤销由本会话产生的原项目记忆。":""),"createProject",{label:name.value.trim()},"确认创建");
      }));
    }
    content.append(project);
  }
  function render() {
    notice.replaceChildren();
    panel.scrollTop=0;
    content.replaceChildren();
    if (data.blocked) {
      content.append(make("p","无法核实最新撤销记录。已停止读取和新增。删除单项不会恢复读取，重置将删除全部设置和项目。"));
      for (const item of data.blockedItems || []) {
        const label=item.label+" · "+item.id.slice(-5)+" · 修订 "+item.revision;
        content.append(make("p",label),button("删除此项",()=>
          review("确认删除「"+label+"」？该操作不能恢复。","delete",{id:item.id},"确认删除")));
      }
      content.append(button("重置记忆",()=>review("确认永久删除全部旧设置和项目关联，保留停读和停止新增状态？","reset",{},"确认重置")));
      return;
    }
    if (data.suspended?.length) content.append(make("p","系统已暂停"+data.suspended.join("和")+"。下方为你的原设置，仍可暂停或删除。"));
    const toggles=make("div","","memory-toggles");
    for (const [key,label] of [["reading","读取"],["writing","新增和修改"]]) {
      const checked=data[key];
      const control=button((checked?"暂停":"开启")+label,()=>{
        const change={reading:data.reading,writing:data.writing,[key]:!checked};
        if (checked) return request("settings",change);
        review(key==="reading"?"允许在指定的共享会话、入口和用途使用已确认条目。历史私有记录不会自动加入。":
          "允许本人添加设置和提出记忆建议。聊天建议需要你逐项确认，不自动保存为有效记忆。","settings",change,"确认开启");
      });
      control.setAttribute("aria-pressed",String(checked));
      toggles.append(control);
    }
    content.append(toggles,make("p","读取"+(data.reading?"已开启":"已暂停")+" · 新增"+(data.writing?"已开启":"已暂停")+
      "。暂停后可继续管理和删除。已发送的内容无法收回。"));
    const nav=make("nav");
    for (const [id,label] of Object.entries(tabs)) {
      const b=button(label,()=>{ tab=id; render(); },tab===id?"primary":"secondary");
      b.setAttribute("aria-pressed",String(tab===id));
      nav.append(b);
    }
    content.append(nav);
    if (tab==="project") projectPanel();
    const list=data.items.filter(m=>tab==="proposed"?proposal(m):
      !proposal(m) && (tab==="project" ? m.scope==="project" : m.scope!=="project"));
    if (!list.length) content.append(make("p",tab==="proposed"?"目前没有建议。发消息说「记住这个项目采用自然周统计」可提出建议。":"还没有保存的条目。"));
    for (const m of list) entry(m);
    if (tab!=="proposed" && data.writing && (tab!=="project" || data.currentProject)) {
      const add=make("article");
      add.append(make("strong",tab==="project"?"添加当前项目的口径":"添加偏好"));
      editor(add);
      content.append(add);
    }
  }
  function bind() {
    open.addEventListener("click",()=>{
      if (!state.conversation || state.conversationBlocked || state.hostChanging) return;
      tab="settings";
      panel.showModal();
      return request();
    });
    $("#memory-close").addEventListener("click",()=>panel.close());
    panel.addEventListener("close",reset);
  }
  return {reset,bind,sync};
}

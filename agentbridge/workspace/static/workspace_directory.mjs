// In-memory only. Never persist drafts, attachments or signed references in browser storage.
export function draftKey(view) {
  return [view.activeId || "private", view.conversations.find(c=>c.id===view.activeId)?.epoch || 0].join("/");
}

export function blankView(view, create) {
  const endpointIds = create.endpointIds || view.endpoints.filter(e=>e.channel==="web").map(e=>e.id);
  const draft = {id:"draft", epoch:0, available:true, title:create.title || "新对话", endpointIds};
  const outgoing={...create};
  delete outgoing.mode;
  return {...view, activeId:"draft", create:outgoing, context:null, messages:[], earlier:null,
    conversations:[draft,...view.conversations]};
}

export function syncHint(view, item, instance) {
  if (!item || item.id!==view?.activeId || !view.capabilities?.["shared-mirror"]) return "";
  const members=view.conversations.find(c=>c.id===item.id)?.endpointIds || [];
  const tg=view.endpoints.find(e=>e.instanceId===instance && e.channel==="telegram" && members.includes(e.id));
  if (!tg) return "仅网页 · 本宿主无私聊成员";
  if (item.archived) return "TG 已暂停 · 已归档";
  if (tg.paused) return "TG 已暂停 · 请在私聊恢复";
  const mode=item.modes?.[instance]||item.sync;
  return ({off:"TG 同步关闭",results:"TG 仅同步回复",all:"TG 同步提问和回复"})[mode] || "";
}

export function createDirectory({document,$,state,api,getScope,turn,toast,reload,restoreComposer,request,sync}) {
  const rail=$("#thread-directory");
  if (!rail?.querySelector) return;
  const input=$("#chat-form").elements.message;
  const list=$("#thread-list"), query=$("#thread-query"), menu=$("#thread-edit");
  const drafts=new Map(), checks=new Map();
  let walking=false;
  let archived=false, offset=0, account, editing, blank, timer, serial=0, busy=false, current, stamp;
  const post=async body=>{
    const scope=getScope();
    const result=await api("/api/conversations",{method:"POST",csrf:true,scope,body:{desktop:1,...body}});
    scope.assertCurrent();
    return result;
  };
  function reset() {
    ++serial;
    clearTimeout(timer);
    rail.hidden=true;
    if (menu.open) menu.close();
    $("#thread-rename").hidden=true;
    $("#thread-sync-state").hidden=true;
    $("#thread-name").value="";
    $("#thread-targets").replaceChildren();
    list.replaceChildren();
    editing=current=stamp=null;
    if (!state.account || account!==state.account) {
      account=state.account;
      blank=null;
      drafts.clear();
      checks.clear();
      offset=0;
      query.value="";
      archived=false;
    }
  }
  function decorate(view) {
    if (account!==state.account) reset();
    return blank && view.capabilities?.directory ? blankView(view,blank) : view;
  }
  function button(label,action) {
    const el=document.createElement("button");
    el.type="button";
    el.textContent=label;
    el.addEventListener("click",action);
    return el;
  }
  function batch() {
    $("#thread-batch").hidden=!checks.size;
    $("#thread-batch").textContent=(archived?"恢复":"归档")+"所选 ("+checks.size+")";
  }
  async function read() {
    const view=state.conversation;
    if (!view?.capabilities?.directory || state.conversationBlocked) return;
    const id=++serial;
    try {
      const result=await post({action:"directory",query:query.value,archived,offset});
      if (id!==serial) return;
      if (offset && !result.items.length) {offset=0; return read();}
      rail.hidden=false;
      $("#thread-archive").textContent=archived?"返回最近":"已归档";
      $("#thread-label").textContent=archived?"已归档":"最近会话";
      $("#thread-prev").disabled=!offset;
      $("#thread-next").disabled=!result.more;
      $("#thread-pages").hidden=!offset&&!result.more;
      current=result.items.find(r=>r.id===view.activeId);
      $("#thread-rename").hidden=!current&&!blank;
      const hint=syncHint(state.conversation,current,state.hostChoices?.default_instance_id);
      $("#thread-sync-state").textContent=hint;
      $("#thread-sync-state").hidden=!hint;
      list.replaceChildren();
      checks.clear();
      batch();
      for (const item of result.items) {
        const row=document.createElement("div");
        row.className="thread-row";
        const check=document.createElement("input");
        check.type="checkbox";
        check.setAttribute("aria-label","选择 "+item.title);
        check.onchange=()=>{if (check.checked) checks.set(item.id,item); else checks.delete(item.id); batch();};
        const open=button((item.pinned?"★ ":"")+item.title,()=>navigate(item));
        const time=new Date(item.activity*1000).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
        open.title=item.title+" · "+time;
        const info=document.createElement("small");
        info.textContent=(item.ticket?"匹配原文 · ":"")+time+(drafts.has(item.id+"/"+item.epoch)?" · 草稿":"");
        open.append(info);
        if (item.id===view.activeId) open.setAttribute("aria-current","true");
        const more=button("⋯",()=>edit(item));
        more.setAttribute("aria-label","管理 "+item.title);
        row.append(check,open,more);
        list.append(row);
      }
      if (!result.items.length) list.textContent=query.value?"未找到可查看的会话":archived?"暂无归档":"还没有会话";
    } catch {
      if (id===serial) {list.textContent="会话加载失败"; current=null; $("#thread-rename").hidden=true; $("#thread-sync-state").hidden=true;}
    }
  }
  function update() {
    if (!state.conversation?.capabilities?.directory || state.conversationBlocked) {rail.hidden=true; return;}
    const view=state.conversation;
    const next=JSON.stringify([view.activeId,state.hostChoices?.default_instance_id,view.endpoints.map(e=>e.paused),view.messages.at(-1)?.seq,view.conversations.map(c=>[c.title,c.epoch,c.available])]);
    if (stamp!==next) {
      stamp=next;
      $("#thread-sync-state").hidden=true;
      if (state.webPage && view.activeId && !view.create && globalThis.history?.state?.workspaceThread!==view.activeId) {
        const h=globalThis.history, next={...h.state,workspaceThread:view.activeId};
        if (!walking && h.state?.workspaceThread) h.pushState(next,"");
        else h.replaceState(next,"");
      }
      void read();
    }
  }
  async function navigate(item) {
    if (busy || state.conversationBlocked || state.hostChanging) return;
    const detachable=state.webPage && !blank && state.activeStreams.size && [...state.activeStreams.values()].every(s=>s.durable);
    if (!detachable && (state.activeStreams.size || input.disabled)) return toast("请等待本轮结束。",true);
    if (state.composerSkillTrial) return toast("请先退出助手试用。",true);
    const scope=getScope(), old=state.conversation;
    if (old.activeId===item?.id || (!item && blank)) {
      if (item?.ticket) await turn.locate(item.ticket);
      else input.focus();
      return;
    }
    busy=true;
    $("#chat-form").inert=true;
    try {
      if (item) await request(scope,{action:"select",conversationId:item.id});
      scope.assertCurrent();
      if (turn.hasDraft() || state.composerAttachments.length || state.composerSkillChoice || old.create?.title)
        drafts.set(draftKey(old),{value:input.value,files:state.composerAttachments,choice:state.composerSkillChoice,
          context:turn.saveDraft(),blank:old.create});
      blank=item?null:drafts.get("draft/0")?.blank || {...old.defaultScope};
      await reload(true);
      if (account!==state.account || state.conversationBlocked || state.conversation?.activeId!==(item?.id||"draft")) return;
      const key=draftKey(state.conversation), saved=drafts.get(key);
      if (saved) {
        input.value=saved.value;
        state.composerAttachments=saved.files;
        turn.restoreDraft(saved.context);
        restoreComposer(saved.choice);
        drafts.delete(key);
      }
      if (item?.ticket) await turn.locate(item.ticket);
      else input.focus();
    } catch {
      if (scope.current()) toast("未切换。请检查会话成员和当前宿主。",true);
    } finally {busy=false;sync();}
  }
  function edit(item) {
    editing=item;
    const field=$("#thread-name");
    field.value=item.title;
    $("#thread-options").hidden=item.id==="draft";
    $("#thread-auto").hidden=!state.conversation.capabilities?.["auto-title"];
    $("#thread-pin").textContent=item.pinned?"取消置顶":"置顶";
    $("#thread-move").textContent=item.archived?"恢复":"归档";
    $("#thread-error").textContent="";
    const session=state.conversation;
    const members=session.conversations.find(c=>c.id===item.id)?.endpointIds||[];
    const destinations=session.endpoints.filter(e=>members.includes(e.id)&&e.channel==="telegram");
    $("#thread-sync").hidden=!session.capabilities?.["shared-mirror"] || !destinations.length || item.id==="draft";
    $("#thread-targets").textContent="只发给本轮宿主对应的已配对私聊，不补发历史。";
    if (destinations.some(e=>e.paused)) $("#thread-targets").textContent+="已暂停的私聊须用 /threads 选择会话才能恢复。";
    for (const e of destinations) {
      const label=document.createElement("label"), mode=$("#thread-mode").cloneNode(true);
      mode.removeAttribute("id");
      mode.hidden=false;
      mode.dataset.instance=e.instanceId;
      mode.value=item.modes?.[e.instanceId]||item.sync||"off";
      label.append(e.label+(e.paused?"（已暂停）":""),mode);
      $("#thread-targets").append(label);
    }
    menu.showModal();
    field.select();
  }
  async function save(payload) {
    if (busy) return;
    busy=true;
    try {
      if (editing?.id==="draft") {
        if (!payload.title || /[\p{C}]|:\/\/|www\.|@|密码|口令|密钥|验证码|token|cookie|secret|password|[0-9]{7}/iu.test(payload.title)) {
          $("#thread-error").textContent="请输入可公开显示的名称，请勿包含链接或凭据。";
          return;
        }
        blank.title=payload.title;
        state.conversation.create.title=payload.title;
        state.conversation.conversations[0].title=payload.title;
      } else {
        await post(payload);
        if (payload.action==="rename") {
          const local=state.conversation.conversations.find(c=>c.id===payload.id);
          if (local) local.title=payload.title;
        }
      }
      menu.close();
      sync();
      await read();
    } catch {
      const msg="未保存。请检查名称或重新打开以核对最新版本。";
      if (menu.open) {
        $("#thread-error").textContent=msg;
        const latest=await post({action:"directory",query:query.value,archived,offset}).catch(()=>null);
        const row=latest?.items.find(r=>r.id===editing?.id);
        if (row && row.titleRevision!==editing.titleRevision && payload.action==="rename") {
          $("#thread-error").textContent="现名为「"+row.title+"」。保留现名请取消，确认覆盖请再次保存。";
          editing=row;
        }
      }
      else toast(msg,true);
      await read();
    } finally {busy=false;}
  }
  function bind() {
    $("#thread-apply").onclick=()=>save({...editing,action:"sync",mode:"off",
      modes:Object.fromEntries([...$("#thread-targets").querySelectorAll("select")].map(m=>[m.dataset.instance,m.value]))});
    $("#template-save").onclick=async()=>{
      const endpointIds=[...$("#conversation-endpoints").querySelectorAll("input:checked")].map(i=>i.value);
      const mode=$("#template-mode").value;
      if (mode!=="off" && !globalThis.confirm("仅向勾选的本人 Telegram 私聊同步对应宿主的"+(mode==="all"?"问题和回复":"回复")+"，仅对以后新建的会话生效。")) return;
      try {
        await post({action:"template",endpointIds,mode});
        const latest=await request(getScope());
        state.conversation.defaultScope=latest.defaultScope;
        $("#conversation-panel").close();
        toast("已保存新对话范围。现有会话保持不变。");
      } catch {$("#conversation-status").textContent="未保存，请检查网页与 Telegram 成员。";}
    };
    $("#thread-new").onclick=()=>navigate();
    $("#thread-sync-state").onclick=()=>{if (current?.id===state.conversation.activeId) edit(current);};
    $("#thread-rename").onclick=()=>edit(current||state.conversation.conversations[0]);
    $("#thread-archive").onclick=()=>{archived=!archived;offset=0;void read();};
    $("#thread-prev").onclick=()=>{offset=Math.max(0,offset-20);void read();};
    $("#thread-next").onclick=()=>{offset+=20;void read();};
    $("#thread-batch").onclick=()=>save({action:"archive",value:!archived,items:[...checks.values()]});
    $("#thread-pin").onclick=()=>save({action:"pin",value:!editing.pinned,items:[editing]});
    $("#thread-move").onclick=()=>save({action:"archive",value:!editing.archived,items:[editing]});
    $("#thread-back").onclick=()=>menu.close();
    menu.addEventListener("close",()=>{editing=null;});
    $("#thread-form").onsubmit=e=>{
      e.preventDefault();
      void save({...editing,action:"rename",title:$("#thread-name").value.trim()});
    };
    $("#thread-auto").onclick=async()=>{
      const row=editing;
      try {
        const {title}=await post({...row,action:"suggest"});
        if (editing===row && globalThis.confirm("改为「"+title+"」并恢复自动命名？"))
          await save({...row,action:"rename",title,auto:true});
      } catch {$("#thread-error").textContent="无法恢复，请刷新后重试。";}
    };
    query.oninput=()=>{offset=0;clearTimeout(timer);timer=setTimeout(read,180);};
    globalThis.addEventListener("popstate",async e=>{
      if (!state.webPage || !state.conversation) return;
      const item=state.conversation.conversations.find(c=>c.id===e.state?.workspaceThread && c.available);
      if (!item) return;
      walking=true;
      try {await navigate(item);} finally {walking=false;}
    });
    globalThis.addEventListener("beforeunload",e=>{
      if (drafts.size||turn.hasDraft()||state.composerAttachments.length) {e.preventDefault();e.returnValue=true;}
    });
  }
  return {reset,bind,decorate,update,read,created:()=>{blank=null;}};
}

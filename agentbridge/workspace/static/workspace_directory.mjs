// In-memory only. Never persist drafts, attachments or signed references in browser storage.
export function draftKey(view) {
  return [view.activeId || "private", view.conversations.find(c=>c.id===view.activeId)?.epoch || 0].join("/");
}

export function blankView(view, create) {
  const endpointIds = create.endpointIds || view.endpoints.filter(e=>e.channel==="web").map(e=>e.id);
  const draft = {id:"draft", epoch:0, available:true, title:create.title || "新对话", endpointIds};
  const outgoing={...create};
  delete outgoing.mode;
  return {...view, activeId:"draft", activeDirectory:null, create:outgoing, context:null, messages:[], earlier:null,
    conversations:[draft,...view.conversations]};
}

export function syncTarget(view, item, instance) {
  if (!item || view?.create || item.id!==view?.activeId || !view.capabilities?.["shared-mirror"]) return;
  const conversation=view.conversations.find(c=>c.id===item.id && c.available && c.epoch===item.epoch);
  if (!conversation) return;
  const members=view.endpoints.filter(e=>e.instanceId===instance && conversation.endpointIds.includes(e.id));
  const tg=members.filter(e=>e.channel==="telegram");
  if (!members.some(e=>e.channel==="web") || tg.length!==1) return;
  return {instance,mode:item.modes?.[instance] ?? item.sync,paused:tg[0].paused,archived:item.archived};
}

export function syncUpdate(item, target, mode) {
  // The API replaces the entire map. Keep every other host's override and the inherited policy.
  return {action:"sync",id:item.id,epoch:item.epoch,syncRevision:item.syncRevision,
    mode:item.sync,modes:{...item.modes,[target.instance]:mode}};
}

export function scopeSelection(view, selected, mode, current) {
  const members=view.endpoints.filter(e=>selected.includes(e.id));
  if (selected.length!==members.length || !members.some(e=>e.channel==="web" && e.id===current)) return;
  if (members.length===1) return {action:"resetTemplate"};
  const hasTelegram=members.some(e=>e.channel==="telegram") && view.capabilities?.["shared-mirror"];
  return {action:"template",endpointIds:selected,mode:hasTelegram ? mode : "off"};
}

export function createDirectory({document,$,state,api,getScope,turn,toast,reload,restoreComposer,request,sync,change,refresh,confirm}) {
  const rail=$("#thread-directory");
  if (!rail?.querySelector) return;
  const input=$("#chat-form").elements.message;
  const list=$("#thread-list"), query=$("#thread-query"), menu=$("#thread-edit");
  const drafts=new Map(), checks=new Map();
  const defaults=$("#thread-defaults"), inline=$("#thread-inline"), quick=$("#thread-sync-state");
  const rename=$("#thread-rename"), inlineName=$("#thread-inline-name");
  const host=()=>state.hostChoices?.default_instance_id;
  const web=()=>state.conversation?.endpoints.find(e=>e.channel==="web" && e.instanceId===host());
  let walking=false, renaming, oneOff=false, fields=[], changingSync=false;
  let frozenTarget, confirmingScope;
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
    if (defaults.open) defaults.close();
    defaults.inert=menu.inert=inline.inert=false;
    endRename();
    $("#chat-title").hidden=false;
    rename.hidden=quick.hidden=$("#thread-pause").hidden=true;
    frozenTarget=null;
    fields=[];
    $("#thread-web").replaceChildren();
    $("#thread-private").replaceChildren();
    $("#thread-name").value="";
    $("#thread-members").replaceChildren();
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
      if (id===serial) list.textContent="会话加载失败";
    }
  }
  function update() {
    if (!state.conversation?.capabilities?.directory || state.conversationBlocked) {
      $("#chat-title").hidden=false;
      rail.hidden=rename.hidden=quick.hidden=$("#thread-pause").hidden=true;
      endRename();
      return;
    }
    rail.hidden=false;
    $("#thread-settings").disabled=!web() || !!state.hostChanging;
    updateHeader();
    const view=state.conversation;
    const next=JSON.stringify([view.activeId,view.activeDirectory?.revision,view.activeDirectory?.titleRevision,host(),view.endpoints.map(e=>e.paused),view.messages.at(-1)?.seq,view.conversations.map(c=>[c.title,c.epoch,c.available])]);
    if (stamp!==next) {
      stamp=next;
      if (state.webPage && view.activeId && !view.create && globalThis.history?.state?.workspaceThread!==view.activeId) {
        const h=globalThis.history, next={...h.state,workspaceThread:view.activeId};
        if (!walking && h.state?.workspaceThread) h.pushState(next,"");
        else h.replaceState(next,"");
      }
      void read();
    }
  }
  async function navigate(item, custom) {
    if (busy || state.conversationBlocked || state.hostChanging) return;
    if (!item && custom && (blank || drafts.has("draft/0"))) {
      return toast("已有未发送的新对话，请先返回该草稿。",true);
    }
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
      const template=old.defaultScope;
      const candidate=custom || drafts.get("draft/0")?.blank || {...template};
      if (!item && candidate.endpointIds && !candidate.endpointIds.includes(web()?.id)) {
        toast("当前网页宿主不在范围内，请切换宿主或修改新对话默认设置。",true);
        return;
      }
      blank=item ? null : candidate;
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
  function endRename() {
    renaming=null;
    inline.hidden=true;
    inlineName.value="";
    $("#thread-heading").hidden=false;
  }
  function updateHeader() {
    const view=state.conversation;
    current=view.create ? view.conversations[0] : view.activeDirectory;
    if (current?.id!==view.activeId) current=null;
    if (renaming && (renaming.id!==current?.id || renaming.epoch!==current.epoch)) endRename();
    rename.hidden=!current;
    $("#chat-title").hidden=!!current;
    rename.querySelector("span").textContent=current?.title || "";
    const target=syncTarget(view,current,host());
    quick.hidden=!target;
    const pause=$("#thread-pause");
    pause.hidden=!target?.paused && !target?.archived;
    pause.textContent=target?.archived ? "归档中，已暂停同步" :
      target?.paused ? "私聊已暂停，可用 /threads 恢复" : "";
    if (!target) {frozenTarget=null;return;}
    quick.title="仅更改当前宿主（"+target.instance+"），不补发历史";
    if (!changingSync) {
      quick.value=target.mode;
      frozenTarget={item:current,target};
    }
    quick.disabled=!!(target.archived || changingSync || state.hostChanging || busy);
  }
  async function changeSync() {
    const snapshot=frozenTarget;
    const mode=quick.value;
    if (changingSync || !snapshot || busy || state.conversationBlocked || state.hostChanging ||
        snapshot.target.instance!==host() || snapshot.item.id!==state.conversation.activeId ||
        snapshot.target.archived || snapshot.target.mode===mode) return updateHeader();
    const {item,target}=snapshot;
    const scope=getScope();
    changingSync=quick.disabled=true;
    try {
      await post(syncUpdate(item,target,mode));
      if (!scope.current()) return;
      if (state.conversation.activeDirectory===item) {
        item.modes={...item.modes,[target.instance]:mode};
        item.syncRevision++;
      }
      await refresh();
      if (scope.current()) toast("已更新本会话当前宿主的同步设置。");
    } catch {
      if (scope.current()) {
        await refresh();
        toast("同步设置未确认，请核对当前会话后重试。",true);
      }
    } finally {
      changingSync=false;
      if (scope.current()) updateHeader();
    }
  }
  function edit(item) {
    editing=item;
    const field=$("#thread-name");
    field.value=item.title;
    $("#thread-auto").hidden=!state.conversation.capabilities?.["auto-title"];
    $("#thread-pin").textContent=item.pinned?"取消置顶":"置顶";
    $("#thread-move").textContent=item.archived?"恢复":"归档";
    $("#thread-error").textContent="";
    const session=state.conversation;
    const members=session.conversations.find(c=>c.id===item.id)?.endpointIds||[];
    const rows=session.endpoints.filter(e=>members.includes(e.id)).map(e=>{
      const row=document.createElement("li");
      row.textContent=e.label+(e.channel==="telegram" && e.activeId===item.id?"（使用中）":"");
      return row;
    });
    $("#thread-members").replaceChildren(...rows);
    $("#thread-leave").hidden=$("#thread-clear").hidden=session.activeId!==item.id;
    $("#thread-fork").disabled=!web() || !!blank || drafts.has("draft/0");
    menu.showModal();
  }
  async function lifecycle(action) {
    if (!editing || busy) return;
    const item=editing, active=state.conversation.activeId===item.id;
    if (action!=="close" && !active) return;
    if (action==="clear" && !confirm("清空「"+item.title+"」在所有成员间共享的历史？此操作无法撤销。")) return;
    if (action==="close" && !confirm("永久关闭「"+item.title+"」？所有成员将退出，中央历史将被清除。")) return;
    if (state.activeStreams.size) {
      $("#thread-error").textContent="请等待本轮答复完成。";
      return;
    }
    menu.close();
    await change({action,conversationId:item.id});
  }
  async function save(payload, direct=false) {
    if (busy || state.conversationBlocked) return;
    const scope=getScope();
    busy=inline.inert=menu.inert=true;
    try {
      if (payload.action==="rename" && !payload.title) throw Error("title");
      if (payload.id==="draft") {
        if (!blank || !state.conversation.create || /[\p{C}]|:\/\/|www\.|@|密码|口令|密钥|验证码|token|cookie|secret|password|[0-9]{7}/iu.test(payload.title)) {
          toast("请输入可公开显示的名称，请勿包含链接或凭据。",true);
          return;
        }
        blank.title=payload.title;
        state.conversation.create.title=payload.title;
        state.conversation.conversations[0].title=payload.title;
      } else {
        await post(payload);
        if (!scope.current()) return;
        if (payload.action==="rename") {
          const local=state.conversation.conversations.find(c=>c.id===payload.id);
          if (local) local.title=payload.title;
          if (current?.id===payload.id && current.titleRevision===payload.titleRevision) {
            current.title=payload.title;
            current.titleRevision++;
          }
        }
      }
      if (direct) endRename();
      else menu.close();
      await refresh();
      if (scope.current()) await read();
    } catch {
      if (!scope.current()) return;
      const msg="未保存。请检查名称或重新打开以核对最新版本。";
      if (direct || !menu.open) {
        toast(msg,true);
        await refresh();
      } else {
        $("#thread-error").textContent=msg;
        const latest=await post({action:"directory",query:query.value,archived,offset}).catch(()=>null);
        const row=latest?.items.find(r=>r.id===editing?.id);
        if (row && row.titleRevision!==editing.titleRevision && payload.action==="rename") {
          $("#thread-error").textContent="现名为「"+row.title+"」。保留现名请取消，确认覆盖请再次保存。";
          editing=row;
        }
      }
    } finally {
      busy=inline.inert=menu.inert=false;
      if (scope.current()) sync();
    }
  }
  function updateScope() {
    confirmingScope=null;
    $("#thread-scope-error").textContent="";
    $("#template-save").textContent=oneOff ? "打开空白对话" : "保存默认设置";
    const paired=fields.some(({node,endpoint})=>endpoint.channel==="telegram" && node.checked);
    const mode=$("#template-mode");
    $("#thread-policy").hidden=oneOff || !state.conversation.capabilities["shared-mirror"];
    mode.disabled=!paired;
    if (!paired) mode.value="off";
    $("#thread-policy-help").textContent=oneOff ? "新会话默认不推送，可进入后单独开启。" :
      paired ? "仅同步至处理本轮的宿主所对应的本人私聊，不补发历史。" : "选择本人私聊后可设置同步方式。";
  }
  function openDefaults(item) {
    const view=state.conversation;
    if (busy || !web() || state.conversationBlocked) return;
    oneOff=!!item;
    const ids=oneOff ? view.conversations.find(c=>c.id===item.id)?.endpointIds : view.defaultScope?.endpointIds;
    $("#thread-defaults-title").textContent=oneOff ? "为新对话选择成员" : "新对话默认设置";
    $("#thread-scope-info").textContent=oneOff ? "另开空白对话，不带入原会话的消息，也不更改默认设置。" :
      "按账号保存，已有会话不变。"+(blank ? "保存后同时更新当前未发送的新对话范围。" : "仅选当前网页时，新对话跟随所选宿主。");

    $("#thread-web").replaceChildren();
    $("#thread-private").replaceChildren();
    fields=view.endpoints.map(endpoint=>{
      const label=document.createElement("label"), node=document.createElement("input");
      node.type="checkbox";
      node.disabled=endpoint.id===web().id;
      node.checked=node.disabled || !!ids?.includes(endpoint.id);
      node.onchange=updateScope;
      const text=document.createElement("span");
      text.textContent=endpoint.label+(node.disabled ? "（当前网页）" : "");
      label.append(node,text);
      $(endpoint.channel==="telegram" ? "#thread-private" : "#thread-web").append(label);
      return {node,endpoint};
    });
    $("#thread-telegram").hidden=!fields.some(f=>f.endpoint.channel==="telegram");
    $("#template-mode").value=view.defaultScope?.mode || "off";
    updateScope();
    defaults.showModal();
  }
  async function applyScope(event) {
    event.preventDefault();
    if (busy || state.conversationBlocked) return;
    const ids=fields.filter(f=>f.node.checked).map(f=>f.endpoint.id);
    const policy=scopeSelection(state.conversation,ids,$("#template-mode").value,web()?.id);
    const error=$("#thread-scope-error");
    if (!policy) {error.textContent="入口已变化，请重新选择。";return;}
    if (oneOff) {
      defaults.close();
      await navigate(null,{endpointIds:ids});
      return;
    }
    if (policy.mode && policy.mode!=="off" && confirmingScope!==JSON.stringify(policy)) {
      confirmingScope=JSON.stringify(policy);
      error.textContent="请确认向勾选的本人 Telegram 私聊同步对应宿主的"+
        (policy.mode==="all"?"提问和回复":"回复")+"。已有会话保持不变。";
      $("#template-save").textContent="确认保存";
      return;
    }
    const scope=getScope();
    busy=defaults.inert=true;
    try {
      await post(policy);
      const latest=await request(scope);
      scope.assertCurrent();
      const saved=latest.defaultScope;
      if (policy.action==="template" && (!saved || saved.mode!==policy.mode ||
          saved.endpointIds.length!==ids.length || !ids.every(id=>saved.endpointIds.includes(id))) ||
          policy.action==="resetTemplate" && saved) throw Error("conflict");
      const view=state.conversation;
      view.defaultScope=saved;
      if (blank && view.create) {
        blank={...saved,...(blank.title ? {title:blank.title} : {})};
        state.conversation=blankView({...view,conversations:view.conversations.filter(c=>c.id!=="draft")},blank);
      }
      defaults.close();
      toast("已保存新对话默认设置。已有会话保持不变。");
    } catch {
      if (scope.current()) error.textContent="未能确认保存结果，请重新打开设置核对可用入口。";
    } finally {
      busy=defaults.inert=false;
      if (scope.current()) sync();
    }
  }
  function bind() {
    $("#thread-settings").onclick=()=>openDefaults();
    $("#thread-dismiss").onclick=()=>defaults.close();
    $("#thread-reset").onclick=()=>{
      for (const {node} of fields) node.checked=node.disabled;
      updateScope();
    };
    $("#template-mode").onchange=updateScope;
    $("#thread-scope").onsubmit=applyScope;
    $("#thread-fork").onclick=()=>{
      const item=editing;
      menu.close();
      openDefaults(item);
    };
    for (const action of ["leave","clear","close"]) $("#thread-"+action).onclick=()=>lifecycle(action);
    quick.onchange=changeSync;
    rename.onclick=()=>{
      if (!current || busy) return;
      renaming={...current};
      inlineName.value=current.title;
      $("#thread-heading").hidden=true;
      inline.hidden=false;
      inlineName.select();
    };
    $("#thread-inline-back").onclick=endRename;
    inlineName.onkeydown=e=>{
      if (e.key==="Escape" && !e.isComposing) {e.preventDefault();endRename();rename.focus();}
    };
    inline.onsubmit=e=>{
      e.preventDefault();
      if (renaming && current?.id===renaming.id)
        void save({...renaming,action:"rename",title:inlineName.value.trim()},true);
    };
    $("#thread-new").onclick=()=>navigate();
    $("#thread-archive").onclick=()=>{archived=!archived;offset=0;void read();};
    $("#thread-prev").onclick=()=>{offset=Math.max(0,offset-20);void read();};
    $("#thread-next").onclick=()=>{offset+=20;void read();};
    $("#thread-batch").onclick=()=>save({action:"archive",value:!archived,items:[...checks.values()]});
    $("#thread-pin").onclick=()=>save({action:"pin",value:!editing.pinned,items:[editing]});
    $("#thread-move").onclick=()=>save({action:"archive",value:!editing.archived,items:[editing]});
    $("#thread-back").onclick=()=>menu.close();
    menu.addEventListener("close",()=>{if (!menu.open) editing=null;});
    $("#thread-form").onsubmit=e=>{
      e.preventDefault();
      void save({...editing,action:"rename",title:$("#thread-name").value.trim()});
    };
    $("#thread-auto").onclick=async()=>{
      const row=editing;
      try {
        const {title}=await post({...row,action:"suggest"});
        if (editing===row && confirm("改为「"+title+"」并恢复自动命名？"))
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

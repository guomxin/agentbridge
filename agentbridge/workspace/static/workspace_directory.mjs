// Persist only plain text and public skill choices, never attachments or signed references.
import {skillChoiceBinding} from "./workspace_skill_choice.mjs";
const BLANK_DRAFT = "draft/0";

export function draftKey(view) {
  return [view.activeId || "empty", view.conversations.find(c=>c.id===view.activeId)?.epoch || 0].join("/");
}

export function blankView(view, create) {
  const endpointIds = create.endpointIds || view.endpoints.filter(e=>e.channel==="web" || e.approved).map(e=>e.id);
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

export function rowSyncTag(view, item, instance) {
  if (!item || item.archived || !view?.capabilities?.["shared-mirror"]) return null;
  const conversation=view.conversations?.find(c=>c.id===item.id && c.available && c.epoch===item.epoch);
  if (!conversation) return null;
  const members=(view.endpoints || []).filter(e=>e.instanceId===instance && conversation.endpointIds.includes(e.id));
  const tg=members.filter(e=>e.channel==="telegram");
  if (!members.some(e=>e.channel==="web") || tg.length!==1) return null;
  const mode=item.modes?.[instance] ?? item.sync;
  if (!mode || mode==="off") return null;
  return {label:tg[0].paused ? "TG 暂停" : "TG", paused:Boolean(tg[0].paused), mode};
}

export function syncUpdate(item, target, mode) {
  // The API replaces the entire map. Keep every other host's override and the inherited policy.
  return {action:"sync",id:item.id,epoch:item.epoch,syncRevision:item.syncRevision,
    mode:item.sync,modes:{...item.modes,[target.instance]:mode}};
}

export function scopeSelection(view, selected, mode, current) {
  const members=view.endpoints.filter(e=>selected.includes(e.id));
  if (selected.length!==members.length || !members.some(e=>e.channel==="web" && e.id===current)) return;
  if (members.length===1 && !view.capabilities?.unified) return {action:"resetTemplate"};
  const hasTelegram=members.some(e=>e.channel==="telegram") && view.capabilities?.["shared-mirror"];
  return {action:"template",endpointIds:selected,mode:hasTelegram ? mode : "off"};
}

export function highlightSnippetParts(text, needle) {
  const source = String(text || "");
  const term = String(needle || "").trim();
  if (!source || !term) return source ? [{ text: source, mark: false }] : [];
  const lowerSource = source.toLowerCase();
  const lowerTerm = term.toLowerCase();
  const parts = [];
  let cursor = 0;
  while (cursor < source.length) {
    const idx = lowerSource.indexOf(lowerTerm, cursor);
    if (idx < 0) {
      parts.push({ text: source.slice(cursor), mark: false });
      break;
    }
    if (idx > cursor) parts.push({ text: source.slice(cursor, idx), mark: false });
    parts.push({ text: source.slice(idx, idx + term.length), mark: true });
    cursor = idx + term.length;
  }
  return parts;
}

export function createDirectory({document,$,state,api,getScope,turn,toast,applySelection,switchView,restoreComposer,resetComposer,request,sync,change,refresh,confirm}) {
  const rail=$("#thread-directory");
  if (!rail?.querySelector) return;
  const history=$("#legacy-messages"), historyContent=$("#legacy-content");
  const input=$("#chat-form").elements.message;
  const list=$("#thread-list"), query=$("#thread-query"), menu=$("#thread-edit");
  const searchScope=$("#thread-search-scope"), searchArchived=$("#thread-search-archived");
  const drafts=new Map(), checks=new Map();
  const defaults=$("#thread-defaults"), inline=$("#thread-inline"), quick=$("#thread-sync-state");
  const rename=$("#thread-rename"), inlineName=$("#thread-inline-name");
  const manageBtn=$("#thread-manage"), drawerOpen=$("#thread-drawer-open");
  const drawerClose=$("#thread-drawer-close"), drawerBackdrop=$("#thread-drawer-backdrop");
  const batchBar=$("#thread-batch-bar"), selectAllBtn=$("#thread-select-all");
  const draftsBar=$("#thread-drafts-bar"), draftsToggle=$("#thread-drafts-toggle"), draftsList=$("#thread-drafts-list");
  const membersMeta=$("#thread-members-meta");
  const host=()=>state.hostChoices?.default_instance_id;
  const hostDisplay=id=>state.hostChoices?.items?.find(i=>i.instance_id===id)?.display_name || id;
  const web=()=>state.conversation?.endpoints.find(e=>e.channel==="web" && e.instanceId===host());
  let renaming, fields=[], changingSync=false, managing=false, visibleItems=[];
  let frozenTarget, confirmingScope, draftsExpanded=false, draftTimer=null;
  let archived=false, offset=0, account, editing, timer, serial=0, busy=false, current, stamp;
  function setManaging(next) {
    managing=Boolean(next);
    if (rail.dataset) rail.dataset.managing=managing?"true":"false";
    if (manageBtn) {
      manageBtn.textContent=managing?"完成":"整理";
      manageBtn.setAttribute("aria-pressed",managing?"true":"false");
    }
    if (!managing) {
      checks.clear();
      for (const box of list.querySelectorAll?.("input[type='checkbox']") || []) box.checked=false;
    }
    batch();
  }
  function setDrawer(open) {
    const show=Boolean(open && !rail.hidden);
    if (rail.dataset) rail.dataset.drawerOpen=show?"true":"false";
    if (drawerBackdrop) drawerBackdrop.hidden=!show;
    if (drawerOpen) drawerOpen.setAttribute("aria-expanded",show?"true":"false");
  }
  const post=async body=>{
    const scope=getScope();
    if (body.action==="archive" && state.conversation?.capabilities?.unified)
      body={...body,expectedRevision:state.conversation.revision,requestKey:crypto.randomUUID()};
    const result=await api("/api/conversations",{method:"POST",csrf:true,scope,body:{desktop:1,...body}});
    scope.assertCurrent();
    return result;
  };
  function reset() {
    ++serial;
    busy=state.conversationSwitching=false;
    clearTimeout(timer);
    clearTimeout(draftTimer);
    draftTimer=null;
    draftsExpanded=false;
    setDrawer(false);
    setManaging(false);
    rail.hidden=true;
    if (drawerOpen) drawerOpen.hidden=true;
    if (draftsBar) draftsBar.hidden=true;
    if (draftsList) { draftsList.hidden=true; draftsList.replaceChildren(); }
    if (draftsToggle) draftsToggle.setAttribute("aria-expanded","false");
    if (history.open) history.close();
    historyContent.replaceChildren();
    if (menu.open) menu.close();
    if (defaults.open) defaults.close();
    defaults.inert=menu.inert=inline.inert=false;
    endRename();
    $("#chat-title").hidden=false;
    rename.hidden=quick.hidden=$("#thread-pause").hidden=true;
    if (membersMeta) {membersMeta.hidden=true; membersMeta.textContent=""; membersMeta.title="";}
    visibleItems=[];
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
      drafts.clear();
      checks.clear();
      offset=0;
      query.value="";
      archived=false;
      if (searchArchived) searchArchived.checked=false;
      if (searchScope) searchScope.hidden=true;
    }
  }
  function decorate(view) {
    if (account!==state.account) reset();
    // A provisional empty view has no membership or history of its own.
    // First dispatch creates a central thread in the same transaction.
    return view.capabilities?.unified && view.access==="empty" && !view.activeId ? blankView(view,{}) : view;
  }
  function button(label,action) {
    const el=document.createElement("button");
    el.type="button";
    el.textContent=label;
    el.addEventListener("click",action);
    return el;
  }
  function batch() {
    if (batchBar) batchBar.hidden=!managing || !visibleItems.length;
    if (selectAllBtn) {
      const allSelected=visibleItems.length>0 && checks.size===visibleItems.length;
      selectAllBtn.textContent=allSelected ? "取消全选" : "全选本页";
      selectAllBtn.disabled=!visibleItems.length;
    }
    $("#thread-batch").hidden=!checks.size;
    $("#thread-batch").textContent=(archived?"恢复":"归档")+"所选 ("+checks.size+")";
  }
  async function read(firstPage) {
    const view=state.conversation;
    if (!view?.capabilities?.directory || state.conversationBlocked) return;
    const id=++serial;
    const activeQuery=String(query.value || "").trim();
    const includeArchived=Boolean(activeQuery && !archived && searchArchived?.checked);
    if (searchScope) searchScope.hidden=!activeQuery || archived;
    try {
      const payload={action:"directory",query:query.value,archived,offset};
      if (includeArchived) payload.includeArchived=true;
      const result=firstPage && !archived && !offset && !activeQuery ? firstPage : await post(payload);
      if (id!==serial) return;
      if (offset && !result.items.length) {offset=0; return read();}
      rail.hidden=false;
      if (drawerOpen) drawerOpen.hidden=false;
      $("#thread-archive").textContent=archived?"返回最近":"已归档";
      $("#thread-legacy").hidden=!archived || !view.capabilities.unified;
      $("#thread-label").textContent=archived?"已归档":includeArchived?"全部匹配":"最近会话";
      visibleItems=result.items;
      if (manageBtn) manageBtn.hidden=!result.items.length;
      if (!result.items.length && managing) setManaging(false);
      $("#thread-prev").disabled=!offset;
      $("#thread-next").disabled=!result.more;
      $("#thread-pages").hidden=!offset&&!result.more;
      const top=list.scrollTop;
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
        const open=button("",()=>navigate(item));
        const label=document.createElement("span");
        label.className="thread-row-title";
        if (item.pinned) {
          const star=document.createElement("span");
          star.className="thread-pin-mark";
          star.setAttribute("aria-hidden","true");
          star.textContent="★";
          label.append(star);
        }
        const titleText=document.createElement("span");
        titleText.className="thread-row-name";
        titleText.textContent=item.title;
        label.append(titleText);
        const time=new Date(item.activity*1000).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
        open.title=item.title+" · "+time;
        const info=document.createElement("small");
        const matchLabel=item.ticket ? (item.matchCount > 1 ? item.matchCount+" 处匹配 · " : "匹配原文 · ") : "";
        info.textContent=matchLabel+time;
        if (item.archived && !archived) {
          const archTag=document.createElement("span");
          archTag.className="thread-archived-tag";
          archTag.textContent="已归档";
          info.append(archTag);
        }
        const syncTag=rowSyncTag(view,item,host());
        if (syncTag) {
          const badge=document.createElement("span");
          badge.className="thread-sync-tag";
          if (syncTag.paused) badge.dataset.paused="true";
          badge.textContent=syncTag.label;
          info.append(badge);
        }
        const itemKey=item.id+"/"+item.epoch;
        if (item.id!==view.activeId && hasParkedDraft(itemKey)) {
          const tag=document.createElement("span");
          tag.className="thread-draft-tag";
          tag.dataset.draftKey=itemKey;
          tag.textContent="草稿";
          const preview=parkedDraftPreview(itemKey);
          if (preview) tag.title=preview.slice(0,80);
          info.append(tag);
        }
        if (activeQuery && item.matchSnippet) {
          const snippet=document.createElement("span");
          snippet.className="thread-row-snippet";
          const rolePrefix=item.matchRole==="user" ? "我：" : item.matchRole==="assistant" ? "助手：" : "";
          if (rolePrefix) {
            const roleNode=document.createElement("span");
            roleNode.className="thread-snippet-role";
            roleNode.textContent=rolePrefix;
            snippet.append(roleNode);
          }
          for (const part of highlightSnippetParts(item.matchSnippet, activeQuery)) {
            const segment=document.createElement(part.mark ? "mark" : "span");
            if (part.mark) segment.className="thread-search-mark";
            segment.textContent=part.text;
            snippet.append(segment);
          }
          open.append(label,snippet,info);
        } else {
          open.append(label,info);
        }
        if (item.id===view.activeId) open.setAttribute("aria-current","true");
        const more=button("⋯",()=>edit(item));
        more.setAttribute("aria-label","管理 "+item.title);
        row.append(check,open,more);
        list.append(row);
      }
      if (!result.items.length) {
        const empty=document.createElement("p");
        empty.className="thread-empty";
        empty.textContent=query.value?"未找到可查看的会话":archived?"暂无归档会话":"还没有会话，点上方新建对话";
        list.replaceChildren(empty);
      }
      list.scrollTop=top;
    } catch {
      if (id===serial) {
        visibleItems=[];
        const err=document.createElement("p");
        err.className="thread-empty";
        err.textContent="会话加载失败";
        list.replaceChildren(err);
      }
    }
  }
  function update({force = false} = {}) {
    if (!state.conversation?.capabilities?.directory || state.conversationBlocked) {
      $("#chat-title").hidden=false;
      setDrawer(false);
      if (drawerOpen) drawerOpen.hidden=true;
      rail.hidden=rename.hidden=quick.hidden=$("#thread-pause").hidden=true;
      endRename();
      return;
    }
    rail.hidden=false;
    if (drawerOpen) drawerOpen.hidden=false;
    $("#thread-settings").disabled=!web() || !!state.hostChanging;
    updateHeader();
    const view=state.conversation;
    if (!account && state.account) account=state.account;
    pruneStaleDrafts(view);
    renderDraftsBar();
    // A manual refresh can change a different thread's archive or pin state
    // without changing the active thread. read() reuses only a matching page.
    const firstPage=view.recentDirectory;
    delete view.recentDirectory;
    const next=JSON.stringify([view.activeId,view.activeDirectory?.revision,view.activeDirectory?.titleRevision,view.activeDirectory?.syncRevision,host(),view.endpoints.map(e=>e.paused),view.messages.at(-1)?.seq,view.conversations.map(c=>[c.title,c.epoch,c.available])]);
    if (force || stamp!==next) {
      stamp=next;
      // Browser history is not a cursor. A reload or Back must never select
      // an old topic on every other device.
      void read(firstPage);
    }
  }
  function storagePrefix() {
    const accountId = state.account?.account_id || state.account?.accountId;
    return accountId ? `agentbridge:draft:${accountId}:` : null;
  }
  function storageKey(key) {
    const prefix = storagePrefix();
    return prefix && key ? `${prefix}${key}` : null;
  }
  // Use a distinct key so old plain text, even pasted JSON, never becomes a selection.
  const choiceKey = key => storageKey("with-skill:" + key);
  const localKey = key => key.replace(/^with-skill:/, "");
  function storedDraft(key) {
    const plain = storageKey(key);
    if (!plain) return null;
    try {
      const entry = globalThis.sessionStorage?.getItem(choiceKey(key));
      const {value, choice} = entry ? JSON.parse(entry) : {value:globalThis.sessionStorage?.getItem(plain)};
      if (typeof value !== "string" || !value.length || value.length > 20000) return null;
      if (!entry) return {value};
      if (choice?.disabled === true) return {value, choice:{disabled:true}};
      const valid = typeof choice?.skill_id === "string" && typeof choice.version === "string" &&
        [choice.profile, choice.source_id].every(v=>v===undefined || typeof v==="string");
      // An unresolved choice must remain visible and prevent an automatic send.
      return {value, choice:valid ? skillChoiceBinding(choice) : {skill_id:"!",version:""}};
    } catch { return null; }
  }
  function readStoredDraft(key) {
    return storedDraft(key)?.value || "";
  }
  function writeStoredDraft(key, text) {
    const plain = storageKey(key);
    if (!plain || turn.isRetrySeed?.()) return;
    removeStoredDraft(key);
    if (!text || text.length > 20000) return;
    const choice = state.composerSkillChoice;
    try {
      if (choice) globalThis.sessionStorage?.setItem(choiceKey(key), JSON.stringify({
        value:text, choice:skillChoiceBinding(choice),
      }));
      else globalThis.sessionStorage?.setItem(plain, text);
    } catch {}
  }
  function removeStoredDraft(key) {
    const sKey = storageKey(key);
    if (!sKey) return;
    try {
      globalThis.sessionStorage?.removeItem(sKey);
      globalThis.sessionStorage?.removeItem(choiceKey(key));
    } catch {}
  }
  function hasParkedDraft(key) {
    return drafts.has(key) || Boolean(readStoredDraft(key));
  }
  function hasDraft(view) {
    if (!view?.activeId || !account || account !== state.account) return false;
    const key = draftKey(view);
    // A switch can clear history before the next directory render prunes it.
    return hasParkedDraft(key) && (key === BLANK_DRAFT ||
      Boolean(state.conversation?.conversations.some(c => c.available && c.id + "/" + c.epoch === key)));
  }
  function parkedDraftPreview(key) {
    const mem = drafts.get(key)?.value;
    return String(mem || readStoredDraft(key) || "").replace(/\s+/g, " ").trim();
  }
  function syncActiveDraftStorage() {
    const view = state.conversation;
    if (!view || account !== state.account || state.conversationBlocked || !view.activeId || state.composerSkillTrial) return;
    const key = draftKey(view);
    const text = input?.value || "";
    if (text && text.length <= 20000 && !state.composerAttachments.length) writeStoredDraft(key, text);
    else removeStoredDraft(key);
  }
  function pruneStaleDrafts(view) {
    if (!view?.capabilities?.unified || !Array.isArray(view.conversations) || account !== state.account) return;
    const valid = new Map();
    for (const conv of view.conversations) {
      if (conv?.available) valid.set(conv.id, String(conv.epoch ?? 0));
    }
    const isValidKey = key => {
      // The provisional composer has no central row. It survives switching to a
      // real thread until explicitly restored, sent, or discarded in this tab.
      if (key === BLANK_DRAFT) return true;
      const slash = key.lastIndexOf("/");
      if (slash <= 0) return false;
      const id = key.slice(0, slash), epoch = key.slice(slash + 1);
      return valid.has(id) && valid.get(id) === epoch;
    };
    for (const key of [...drafts.keys()]) {
      if (!isValidKey(key)) {
        drafts.delete(key);
        removeStoredDraft(key);
      }
    }
    const prefix = storagePrefix();
    if (prefix) {
      try {
        const storage = globalThis.sessionStorage;
        if (storage) {
          for (const fullKey of Object.keys(storage)) {
            if (!fullKey.startsWith(prefix)) continue;
            const key = localKey(fullKey.slice(prefix.length));
            if (!isValidKey(key)) storage.removeItem(fullKey);
          }
        }
      } catch {}
    }
  }
  function collectParkedDrafts() {
    const view = state.conversation;
    if (!view?.capabilities?.unified || !Array.isArray(view.conversations) || account !== state.account) return [];
    const activeKey = view.activeId ? draftKey(view) : "";
    const byId = new Map(view.conversations.filter(c => c?.available).map(c => [c.id, c]));
    const keys = new Set(drafts.keys());
    const prefix = storagePrefix();
    if (prefix) {
      try {
        const storage = globalThis.sessionStorage;
        if (storage) {
          for (const fullKey of Object.keys(storage)) {
            if (fullKey.startsWith(prefix)) keys.add(localKey(fullKey.slice(prefix.length)));
          }
        }
      } catch {}
    }
    const items = [];
    for (const key of keys) {
      if (!key || key === activeKey) continue;
      const slash = key.lastIndexOf("/");
      if (slash <= 0) continue;
      const id = key.slice(0, slash), epoch = Number(key.slice(slash + 1));
      const conv = key === BLANK_DRAFT ? {epoch: 0, title: "未发送的新对话"} : byId.get(id);
      if (!conv || conv.epoch !== epoch) continue;
      const preview = parkedDraftPreview(key);
      const mem = drafts.get(key);
      if (!preview && !mem?.files?.length && !mem?.choice) continue;
      items.push({ key, id, epoch, title: conv.title || "未命名会话", preview: preview || "含暂存附件或设置" });
    }
    return items;
  }
  function discardDraft(key) {
    drafts.delete(key);
    removeStoredDraft(key);
    for (const tag of list.querySelectorAll?.(".thread-draft-tag") || []) {
      if (tag.dataset?.draftKey === key) tag.remove();
    }
    renderDraftsBar();
  }
  function renderDraftsBar() {
    if (!draftsBar) return;
    const parked = collectParkedDrafts();
    if (!parked.length) {
      draftsBar.hidden = true;
      draftsExpanded = false;
      if (draftsList) { draftsList.hidden = true; draftsList.replaceChildren(); }
      if (draftsToggle) draftsToggle.setAttribute("aria-expanded", "false");
      return;
    }
    draftsBar.hidden = false;
    if (draftsToggle) {
      draftsToggle.textContent = "暂存草稿 (" + parked.length + ")";
      draftsToggle.setAttribute("aria-expanded", draftsExpanded ? "true" : "false");
    }
    if (!draftsList) return;
    draftsList.hidden = !draftsExpanded;
    draftsList.replaceChildren();
    if (!draftsExpanded) return;
    for (const item of parked) {
      const row = document.createElement("div");
      row.className = "thread-draft-item";
      const jump = document.createElement("button");
      jump.type = "button";
      jump.className = "thread-draft-jump";
      const titleEl = document.createElement("strong");
      titleEl.textContent = item.title;
      const previewEl = document.createElement("small");
      previewEl.textContent = item.preview.length > 36 ? item.preview.slice(0, 36) + "…" : item.preview;
      jump.append(titleEl, previewEl);
      jump.addEventListener("click", () => {
        draftsExpanded = false;
        renderDraftsBar();
        return item.key === BLANK_DRAFT ? openBlankDraft() : navigate({ id: item.id, epoch: item.epoch });
      });
      if (item.key === BLANK_DRAFT) jump.title = "新建对话并恢复草稿，不会自动发送";
      const drop = document.createElement("button");
      drop.type = "button";
      drop.className = "thread-draft-discard";
      drop.textContent = "×";
      drop.title = "丢弃草稿";
      drop.setAttribute("aria-label", "丢弃草稿 " + item.title);
      drop.addEventListener("click", () => discardDraft(item.key));
      row.append(jump, drop);
      draftsList.append(row);
    }
  }
  function clearDraft(view = state.conversation) {
    state.restoredDraftNotice = null;
    if (!view) return;
    const key = draftKey(view);
    drafts.delete(key);
    removeStoredDraft(key);
    renderDraftsBar();
  }
  function saveDraft(old) {
    if (!old?.activeId || !account || account!==state.account) return false;
    clearTimeout(draftTimer);
    if (turn.isRetrySeed?.() && !state.composerAttachments.length && !state.composerSkillChoice) return false;
    const key=draftKey(old);
    const content = key === BLANK_DRAFT ? input.value?.trim() : turn.hasDraft();
    if (content || state.composerAttachments.length || state.composerSkillChoice) {
      drafts.set(key,{value:input.value, files:[...state.composerAttachments],
        choice:state.composerSkillChoice,context:turn.saveDraft()});
      // Mirror only safe ordinary plain text (never attachments, trusted form fields, or signed refs).
      if (input.value && input.value.length <= 20000 && !state.composerAttachments.length && !state.composerSkillTrial) {
        writeStoredDraft(key, input.value);
      } else {
        removeStoredDraft(key);
      }
    } else {
      drafts.delete(key);
      removeStoredDraft(key);
    }
    renderDraftsBar();
    return drafts.has(key);
  }
  function showRestoredDraftHint(key) {
    state.restoredDraftNotice = input?.value?.trim() ? key : null;
    const bar = $("#composer-context");
    if (!bar || !bar.hidden || !input?.value?.trim()) return;
    const label = document.createElement("span");
    label.textContent = "已恢复暂存草稿";
    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.className = "secondary";
    clearBtn.textContent = "清空草稿";
    clearBtn.addEventListener("click", () => {
      state.restoredDraftNotice = null;
      input.value = "";
      resetComposer?.();
      drafts.delete(key);
      removeStoredDraft(key);
      bar.replaceChildren();
      bar.hidden = true;
      input.dispatchEvent?.(new Event("input"));
      input.focus?.();
    });
    bar.replaceChildren(label, clearBtn);
    bar.hidden = false;
  }
  function restoreDraft() {
    const view=state.conversation;
    if (!view || account!==state.account || state.conversationBlocked) return;
    const key=draftKey(view), saved=drafts.get(key);
    if (!view.conversations.some(c=>c.id===view.activeId && c.available)) return;
    if (saved) {
      input.value=saved.value;
      state.composerAttachments=saved.files;
      turn.restoreDraft(saved.context);
      restoreComposer(saved.choice);
      drafts.delete(key);
      removeStoredDraft(key);
      renderDraftsBar();
      showRestoredDraftHint(key);
      return;
    }
    if (!input.value) {
      const stored = storedDraft(key);
      if (stored) {
        input.value = stored.value;
        if (stored.choice) restoreComposer(stored.choice);
        removeStoredDraft(key);
        renderDraftsBar();
        showRestoredDraftHint(key);
      }
    }
  }
  async function openBlankDraft() {
    const owner = state.account, previous = state.conversation;
    if (!owner || owner !== account || !previous || previous.create || !hasParkedDraft(BLANK_DRAFT)) return;
    const saved = drafts.get(BLANK_DRAFT);
    const parked = saved || storedDraft(BLANK_DRAFT);
    const files = saved?.files || [];
    if (files.some(file => file.sharedConversation !== "draft")) {
      toast("附件所属会话已改变，请在原草稿中重新选择。", true);
      return;
    }
    const target = await navigate();
    // The user explicitly opened this draft. Only a confirmed, newly created
    // empty thread may receive local files. Never transfer signed context.
    if (!target || target !== state.conversation || account !== owner || state.account !== owner ||
        drafts.get(BLANK_DRAFT) !== saved || state.conversationBlocked || target.create || target.messages.length ||
        previous.conversations.some(c => c.id === target.activeId) ||
        !target.conversations.some(c => c.id === target.activeId && c.available && c.epoch === 1) ||
        turn.hasDraft() || state.composerAttachments.length || state.composerSkillChoice || state.composerSkillTrial) return;
    const value = parked?.value;
    if (!saved && !value) return;
    input.value = value;
    state.composerAttachments = files.map(file => ({...file, sharedConversation: target.activeId}));
    restoreComposer(parked?.choice);
    discardDraft(BLANK_DRAFT);
    input.dispatchEvent?.(new Event("input"));
    showRestoredDraftHint(draftKey(target));
  }
  async function navigate(item) {
    if (busy || state.conversationBlocked || state.hostChanging) return;
    const detachable=state.webPage && state.activeStreams.size && [...state.activeStreams.values()].every(s=>s.durable && !s.creating);
    if (!detachable && (state.activeStreams.size || input.disabled)) return toast("请等待本轮结束。",true);
    if (state.composerSkillTrial) return toast("请先完成或取消助手试用。",true);
    const scope=getScope(), old=state.conversation;
    if (switchView && await switchView("chat") === false) return;
    if (!scope.current() || state.conversation !== old || busy || state.hostChanging) return;
    setDrawer(false);
    if (item?.archived && old.capabilities?.unified) {
      toast("该会话已归档，请先恢复后再进入。");
      edit(item);
      return;
    }
    if (item && old.activeId===item.id) {
      if (item.ticket) await turn.locate(item.ticket);
      else input.focus();
      return;
    }
    if (!old.capabilities?.unified) return toast("请更新工作台后再切换会话。",true);
    busy=state.conversationSwitching=true;
    scope.replace("conversation-read").dispose();
    sync();
    try {
      const result=await request(scope,item ? {action:"select",conversationId:item.id,epoch:item.epoch} : {action:"create"});
      scope.assertCurrent();
      if (!result.activeId || state.conversation!==old || result.revision<old.revision ||
          (item && (item.id!==result.activeId || (item.epoch!=null && item.epoch!==result.epoch))))
        throw Error("missing selection");
      applySelection(result);
    } catch {
      if (scope.current()) {
        toast("未能确认切换结果，正在核对当前会话。",true);
        await refresh({detach:true,reconcile:true});
      }
      return;
    } finally {
      if (scope.current()) {busy=state.conversationSwitching=false;sync();}
    }
    if (account!==state.account || state.conversationBlocked) return;
    const selected=state.conversation;
    if (item?.ticket) await turn.locate(item.ticket);
    else input.focus();
    return selected;
  }
  function endRename() {
    renaming=null;
    inline.hidden=true;
    inlineName.value="";
    $("#thread-heading").hidden=false;
  }
  function updateHeader() {
    const view=state.conversation;
    current=view.create ? null : view.activeDirectory;
    if (current?.id!==view.activeId) current=null;
    if (renaming && (renaming.id!==current?.id || renaming.epoch!==current.epoch)) endRename();
    rename.hidden=!current;
    $("#chat-title").hidden=!!current;
    rename.querySelector("span").textContent=current?.title || "";
    if (membersMeta) {
      const conv=view.conversations?.find(c=>c.id===view.activeId && c.available);
      const members=conv ? (view.endpoints || []).filter(e=>conv.endpointIds.includes(e.id)) : [];
      const webCount=members.filter(e=>e.channel==="web").length;
      const tgCount=members.filter(e=>e.channel==="telegram").length;
      const summary=[webCount && webCount+" 网页", tgCount && tgCount+" Telegram"].filter(Boolean).join(" · ");
      membersMeta.textContent=summary;
      membersMeta.title=members.map(e=>e.label).join("、");
      membersMeta.hidden=!summary;
    }
    const target=syncTarget(view,current,host());
    quick.hidden=!target;
    const pause=$("#thread-pause");
    pause.hidden=!target?.paused && !target?.archived;
    pause.textContent=target?.archived ? "归档中，已暂停同步" :
      target?.paused ? "推送已暂停，可用 /resume 恢复" : "";
    if (!target) {frozenTarget=null;return;}
    const name=hostDisplay(target.instance);
    quick.title="仅更改当前宿主（"+name+"），不补发历史";
    quick.ariaLabel=name+" 的 TG 推送";
    const labels={off:"TG 推送关闭",results:"TG 仅回复",all:"TG 提问和回复"};
    for (const option of quick.options || []) {
      const label=name+" · "+labels[option.value];
      if (option.textContent!==label) option.textContent=label;
    }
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
      if (scope.current()) toast("已更新当前宿主的消息推送设置。");
    } catch {
      if (scope.current()) {
        await refresh();
        toast("同步设置未确认，请核对当前会话后重试。",true);
      }
    } finally {
      changingSync=false;
      // A live reply can postpone the full read. Reflect a confirmed edit in
      // both controls immediately, including when the selection is unchanged.
      if (scope.current()) update();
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
    $("#thread-clear").hidden=session.activeId!==item.id;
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
    await change({action,conversationId:item.id,epoch:item.epoch});
  }
  async function save(payload, direct=false) {
    if (busy || state.conversationBlocked) return;
    if (payload.action==="archive" && payload.value===true) {
      const activeId=state.conversation?.activeId;
      const hitsActive=Boolean(activeId && payload.items?.some(i=>i.id===activeId));
      if (hitsActive && state.activeStreams.size) {
        const msg="请等待本轮答复完成后再归档当前会话。";
        if (menu.open) $("#thread-error").textContent=msg;
        else toast(msg,true);
        return;
      }
      const hasOpenTask=hitsActive && state.conversation.messages?.some(m =>
        m.task && ["active","running","waiting_user","outcome_unknown"].includes(m.task.status));
      if (hasOpenTask && !confirm("该会话仍有未完成的业务任务。归档后将暂停同步且无法继续通过会话卡片审批（可在归档目录恢复）。确认归档吗？")) {
        return;
      }
    }
    const scope=getScope();
    busy=inline.inert=menu.inert=true;
    if (menu.open) $("#thread-error").textContent="";
    try {
      if (payload.action==="rename" && !payload.title)
        throw Object.assign(new Error("会话名称不能为空。"), {code:"INVALID_REQUEST"});
      {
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
      if (payload.action==="archive") setManaging(false);
      await refresh();
      if (scope.current()) await read();
    } catch (error) {
      if (!scope.current()) return;
      const reason=error?.code==="INVALID_REQUEST" && typeof error.message==="string" &&
        error.message && error.message!==error.code ? error.message : "";
      let msg=reason || "未保存。请检查名称或重新打开以核对最新版本。";
      if (direct || !menu.open) {
        if (direct && payload.action==="rename" && !reason) {
          await refresh();
          if (!scope.current()) return;
          if (renaming && current?.id===renaming.id && current.epoch===renaming.epoch &&
              current.titleRevision!==renaming.titleRevision) {
            msg="现名为「"+current.title+"」。保留现名请取消，确认覆盖请再次保存。";
            renaming={...current};
          }
          toast(msg,true);
        } else {
          toast(msg,true);
          if (!reason) await refresh();
        }
      } else {
        $("#thread-error").textContent=msg;
        if (!reason) {
          const latest=await post({action:"directory",query:query.value,archived,offset}).catch(()=>null);
          const row=latest?.items.find(r=>r.id===editing?.id);
          if (row && row.titleRevision!==editing.titleRevision && payload.action==="rename") {
            $("#thread-error").textContent="现名为「"+row.title+"」。保留现名请取消，确认覆盖请再次保存。";
            editing=row;
          }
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
    $("#template-save").textContent="保存设置";
    const paired=fields.some(({node,endpoint})=>endpoint.channel==="telegram" && node.checked);
    const mode=$("#template-mode");
    $("#thread-policy").hidden=!state.conversation.capabilities["shared-mirror"];
    mode.disabled=!paired;
    if (!paired) mode.value="off";
    $("#thread-policy-help").textContent=paired ?
      "只向处理本轮的宿主对应的本人私聊推送。关闭推送仍可在已连接入口接续。" : "选择本人私聊后可设置消息推送。";
  }
  function openDefaults() {
    const view=state.conversation;
    if (busy || !web() || state.conversationBlocked) return;
    const ids=view.defaultScope?.endpointIds;
    $("#thread-defaults-title").textContent="已连接入口与消息推送";
    $("#thread-scope-info").textContent="所有已授权入口共用当前话题。勾选私聊允许它访问之后新建的会话，不开放历史记录。";
    $("#thread-web").replaceChildren();
    $("#thread-private").replaceChildren();
    fields=view.endpoints.map(endpoint=>{
      const label=document.createElement("label"), node=document.createElement("input");
      node.type="checkbox";
      node.disabled=endpoint.channel==="web";
      node.checked=node.disabled || (ids ? ids.includes(endpoint.id) : endpoint.approved===true);
      node.onchange=updateScope;
      const text=document.createElement("span");
      text.textContent=endpoint.label+(endpoint.id===web().id ? "（当前网页）" : "");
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
      state.conversation.defaultScope=saved;
      defaults.close();
      toast("已保存入口与消息推送设置，原会话权限保持不变。");
    } catch {
      if (scope.current()) error.textContent="未能确认保存结果，请重新打开设置核对可用入口。";
    } finally {
      busy=defaults.inert=false;
      if (scope.current()) sync();
    }
  }
  async function readHistory() {
    if (!archived || !state.conversation?.capabilities?.unified || !web() || state.hostChanging) return;
    const selectedHost=host(), scope=getScope().replace("previous-messages");
    historyContent.textContent="正在读取…";
    history.showModal();
    history.onclose=()=>{scope.dispose();historyContent.replaceChildren();};
    try {
      const {messages}=await api("/api/chat/history?limit=200",{scope});
      if (!scope.current() || !history.open || selectedHost!==host()) return;
      historyContent.replaceChildren();
      for (const row of messages || []) {
        if (row.instanceId!==selectedHost || !["user","assistant"].includes(row.role) || !row.text) continue;
        const label=document.createElement("strong"), content=document.createElement("p");
        label.textContent=(row.role==="user" ? "我" : "助手") + " · " + (row.timestamp || "");
        content.textContent=String(row.text).replace(/https?:\/\/\S+/gi,"[历史链接已隐藏]");
        historyContent.append(label,content);
      }
      if (!historyContent.childElementCount) historyContent.textContent="此宿主暂无历史消息。";
    } catch {
      if (scope.current()) historyContent.textContent="暂时无法读取以前的消息。";
    }
  }
  function bind() {
    $("#thread-legacy").onclick=readHistory;
    $("#thread-settings").onclick=()=>openDefaults();
    $("#thread-dismiss").onclick=()=>defaults.close();
    $("#thread-reset").onclick=()=>{
      for (const {node} of fields) node.checked=node.disabled;
      updateScope();
    };
    $("#template-mode").onchange=updateScope;
    $("#thread-scope").onsubmit=applyScope;
    for (const action of ["clear","close"]) $("#thread-"+action).onclick=()=>lifecycle(action);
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
    if (draftsToggle) draftsToggle.onclick=()=>{draftsExpanded=!draftsExpanded;renderDraftsBar();};
    input?.addEventListener?.("input",()=>{
      state.restoredDraftNotice=null;
      clearTimeout(draftTimer);
      draftTimer=setTimeout(syncActiveDraftStorage,300);
    });
    if (manageBtn) manageBtn.onclick=()=>setManaging(!managing);
    if (selectAllBtn) selectAllBtn.onclick=()=>{
      if (!managing || !visibleItems.length) return;
      const allSelected=checks.size===visibleItems.length;
      checks.clear();
      const boxes=[...(list.querySelectorAll?.("input[type='checkbox']") || [])];
      if (!allSelected) visibleItems.forEach((item, idx) => {
        checks.set(item.id, item);
        if (boxes[idx]) boxes[idx].checked=true;
      });
      else boxes.forEach(box => { box.checked=false; });
      batch();
    };
    if (drawerOpen) drawerOpen.onclick=()=>setDrawer(true);
    if (drawerClose) drawerClose.onclick=()=>setDrawer(false);
    if (drawerBackdrop) drawerBackdrop.onclick=()=>setDrawer(false);
    $("#service-streams")?.addEventListener?.("click",e=>{if (e.target?.closest?.("button")) setDrawer(false);});
    query.onkeydown=e=>{
      if (e.key==="Escape" && !e.isComposing && query.value) {
        e.preventDefault();
        query.value="";
        offset=0;
        clearTimeout(timer);
        void read();
      }
    };
    globalThis.addEventListener("keydown",e=>{
      if (e.key==="Escape" && rail.dataset?.drawerOpen==="true") return setDrawer(false);
      if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key?.toLowerCase()==="k" && !rail.hidden) {
        if (document.querySelector?.("dialog[open]")) return;
        e.preventDefault();
        if (globalThis.innerWidth <= 820) setDrawer(true);
        query.focus?.();
        query.select?.();
      }
    });
    $("#thread-archive").onclick=()=>{
      archived=!archived;
      if (archived && searchArchived) searchArchived.checked=false;
      offset=0;
      setManaging(false);
      void read();
    };
    if (searchArchived) searchArchived.onchange=()=>{offset=0;void read();};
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
    globalThis.addEventListener("popstate",()=>{if (state.webPage) void refresh();});
    globalThis.addEventListener("pagehide",()=>{clearTimeout(draftTimer);syncActiveDraftStorage();});
    globalThis.addEventListener("beforeunload",e=>{
      pruneStaleDrafts(state.conversation);
      if (drafts.size||turn.hasDraft()||state.composerAttachments.length) {e.preventDefault();e.returnValue=true;}
    });
  }
  return {reset,bind,decorate,update,read,saveDraft,hasDraft,restoreDraft,clearDraft,discardDraft,navigate,
    flushDraft:()=>{clearTimeout(draftTimer);syncActiveDraftStorage();},
    listParkedDrafts:collectParkedDrafts,
    openDrawer:()=>setDrawer(true),
    closeDrawer:()=>setDrawer(false),
    isBusy:()=>busy||menu.open||defaults.open||!!renaming,
    created:()=>discardDraft(BLANK_DRAFT)};
}

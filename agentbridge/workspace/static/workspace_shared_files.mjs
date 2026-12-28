// Only the authenticated page preview endpoint can supply pixels. Never render
// an uploaded PDF, URL, filename or OCR output as HTML.
export const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
function enabledEntry(state, feature) {
  const conversation = state.conversation;
  return conversation?.activeId && conversation.endpoints?.find(entry =>
    entry.channel === "web" && entry.activeId === conversation.activeId && entry[feature] === true &&
    entry.instanceId === state.hostChoices?.default_instance_id)?.instanceId;
}
export const sheetEntry = state => enabledEntry(state, "xlsxLookup");
export const webpEntry = state => enabledEntry(state, "sharedWebp");

export function sharedFiles({node,message,document,state,api,getScope,refresh,toast,confirm,executeChatMessage,control}) {
  const source = state.conversation;
  const used = message.role === "assistant" && message.contextUsage?.media;
  const current = file => state.conversation?.activeId === source.activeId
    && state.conversation?.revision === source.revision && !state.conversationBlocked
    && state.conversation.messages.some(m => m.seq === message.seq && (used
      ? m.contextUsage?.media?.id === file.id && m.contextUsage.media.page === file.page
      : m.sharedFiles?.some(f => f.id === file.id)))
    && Date.now() < file.expires * 1000;
  const busy = () => {
    if (state.hostChanging) {
      toast("正在切换宿主，切换完成后请重新选择附件操作。");
    } else if (state.activeStreams.size) {
      toast("请等待当前回复完成后再操作附件。");
    } else if (state.hostBlocked) {
      toast("请切换到已加入此会话的宿主。",true);
    } else return false;
    return true;
  };
  const button = (text,fn) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "secondary";
    btn.textContent = text;
    btn.addEventListener("click",fn);
    return btn;
  };
  // Only the authenticated conversation endpoint can redeem a prepared file.
  // The answer, message history and DOM never contain a downstream URL.
  for (const file of message.toolFiles || []) {
    const download = button("下载 " + file.name, async () => {
      if (busy() || download.disabled) return;
      const scope = getScope();
      const live = () => scope.current() && !state.conversationBlocked &&
        state.conversation?.activeId === source.activeId && state.conversation.revision === source.revision &&
        (control ? control.current() : state.conversation.messages.some(m => m.seq === message.seq &&
          m.toolFiles?.some(f => f.id === file.id && f.name === file.name && f.bytes === file.bytes)));
      if (!live()) return toast("文件所在会话已变化，请刷新。",true);
      download.disabled = true;
      try {
        const body = {action:"toolFile",id:file.id,conversationId:source.activeId,expectedRevision:source.revision,
          ...(control ? await control.fields() : {})};
        const result = await api("/api/conversations",{scope,method:"POST",csrf:true,timeoutMs:30000,body});
        if (!live()) return;
        if (result.id !== file.id || result.filename !== file.name)
          throw new Error("File identity mismatch");
        const bytes = Uint8Array.from(atob(result.contentBase64), ch => ch.charCodeAt(0));
        const digest = await crypto.subtle.digest("SHA-256",bytes);
        const hex = Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2,"0")).join("");
        if (hex !== result.sha256 || bytes.length !== file.bytes) throw new Error("Invalid download");
        if (!live()) return;
        const url = URL.createObjectURL(new Blob([bytes],{type:"application/octet-stream"}));
        const link = document.createElement("a");
        link.href = url;
        link.download = file.name;
        try { link.click(); } finally { setTimeout(() => URL.revokeObjectURL(url),30000); }
        const receipt = await api("/api/conversations",{scope,method:"POST",csrf:true,timeoutMs:10000,
          body:{...body,action:"toolFileAck",sha256:hex}}).catch(() => null);
        if (live() && !receipt?.received) toast("下载已发起，未确认回执。请先检查浏览器下载记录。",true);
      } catch {
        if (scope.current()) toast("文件已失效或无法核验，请刷新后检查原记录。",true);
      } finally {
        download.disabled = false;
      }
    });
    node.append(download);
  }
  for (const file of used?.id ? [used] : message.sharedFiles || []) {
    const box = document.createElement("section");
    box.className = "shared-file";
    const label = "第 " + file.number + " 个文件";
    const actions = document.createElement("div");
    const page = used ? null : document.createElement("select");
    const sheet = file.mime === XLSX;
    const selectedPage = () => used ? file.page : sheet && file.pages === 1 ? 1 : Number(page.value);
    const preview = document.createElement("div");
    let serial=0;
    const hide = () => { serial++; preview.replaceChildren(); };
    async function manage(action) {
      if (!current(file)) return toast("原文件或会话已变化，请刷新。",true);
      if (busy()) return;
      if (action==="mediaDelete" && !confirm("移除后，本会话内依赖该文件的提取结果和回答也将失效。已送达的内容无法收回。确定移除吗？")) return;
      const revision=++serial, scope=getScope();
      const body={action,id:file.id,page:selectedPage(),conversationId:source.activeId,expectedRevision:source.revision};
      try {
        const result=await api("/api/conversations",{scope,method:"POST",csrf:true,timeoutMs:30000,body});
        if (!scope.current()) return;
        if (action==="mediaDelete") {
          hide();
          await refresh();
          return;
        }
        if (!current(file) || revision!==serial || result.page!==body.page || result.mime!=="image/jpeg") return;
        const image=document.createElement("img");
        image.alt=(file.name || label)+" · 第 "+body.page+" 页";
        image.src="data:image/jpeg;base64,"+result.content;
        preview.replaceChildren(image,button("收起预览",hide));
      } catch {
        if (scope.current()) toast("无法核验这份附件，请刷新后核对文件和页码。",true);
      }
    }
    async function command(kind) {
      if (!current(file) || !state.conversation.context) return toast("原文件或会话已变化，请刷新。",true);
      if (sheet && (!sheetEntry(state) || sheetEntry(state) !== message.instanceId))
        return toast("请返回上传表格的网页入口。",true);
      if (busy()) return;
      const selection = label+"第 "+selectedPage()+" 页";
      const question = {
        detail:"按"+selection+"的设备编号查询智慧照明 RTU 详情",
        alarms:"按"+selection+"的设备编码查询智慧照明告警",
        numbers:"核对"+selection+"的数字", literal:"核对"+selection+"的原文", local:"提取"+selection,
        text:"把"+selection+"的文字发给模型", image:"把"+selection+"发给模型"
      }[kind];
      await executeChatMessage(question,undefined,[],undefined,undefined,undefined,undefined,undefined,
        {...state.conversation.context,reply:Math.ceil(message.seq/2),skipMemory:true});
    }
    if (used) {
      const note=document.createElement("small");
      const scope={"utf8-lines":"UTF-8 纯文本，按行分页","text-layer":"仅 PDF 文字层，未核对插图","ocr-regions":"仅本地识别区域","rendered-page":"整页静态渲染图"}[file.coverage];
      note.textContent=label+" · 第 "+file.page+" 页"+(scope ? " · "+scope : "")+(file.model ? " · 模型概括可能省略数字" : "");
      actions.append(note);
      if (file.coverage !== "utf8-lines") actions.append(button("回查原页",()=>manage("mediaPreview")));
      if (file.model) actions.append(button("核对数字",()=>command("numbers")),button("核对原文",()=>command("literal")));
      box.append(actions,preview);
      node.append(box);
      continue;
    }
    const heading = document.createElement("strong");
    heading.textContent = label+" · "+file.name;
    const meta = document.createElement("span");
    const expiry = new Date(file.expires*1000).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
    meta.textContent = file.pages + " 页 · " + Math.ceil(file.bytes/1024) + " KiB · " + expiry + " 到期";
    if (sheet) {
      meta.textContent = file.pages + " 张工作表 · " + Math.ceil(file.bytes/1024) + " KiB · " + expiry + " 到期";
      const note = document.createElement("small");
      note.textContent = "仅在上传入口核对设备字段。确认后才会查询智慧照明，不会发送原件。";
      if (sheetEntry(state) && sheetEntry(state) === message.instanceId) {
        if (file.pages > 1) {
          page.setAttribute("aria-label",label+"的工作表");
          for (let i=1; i<=file.pages; i++) {
            const option=document.createElement("option");
            option.value=String(i);
            option.textContent="第 "+i+" 张工作表";
            page.append(option);
          }
          page.value="1";
          actions.append(page);
        }
        actions.append(button("核对编号查详情",()=>command("detail")),button("核对编码查告警",()=>command("alarms")));
      }
      actions.append(button("移除",()=>manage("mediaDelete")));
      box.append(heading,meta,actions,note);
      node.append(box);
      continue;
    }
    if (file.album) {
      meta.textContent += " · 相册 " + file.album.slice(0,4) + " · 原消息 " + file.order + " 的第 " + file.part + " 件";
      if (file.albumReceived) meta.textContent += " · 按已收原序第 " + file.receivedPosition + " 件（已收 " + file.albumReceived + " 件，总数未知）";
    }
    page.setAttribute("aria-label",label+"的页码");
    for (let i=1; i<=file.pages; i++) {
      const option = document.createElement("option");
      option.value=String(i);
      option.textContent="第 "+i+" 页";
      page.append(option);
    }
    page.value="1";
    const textOnly = /^(?:text\/|application\/(?:xml|json|yaml)$)/.test(file.mime);
    actions.append(page);
    if (!textOnly) actions.append(button("预览",()=>manage("mediaPreview")));
    actions.append(button("提取文字",()=>command("local")),button("核对数字",()=>command("numbers")));
    if (!textOnly) actions.append(button("概括页图",()=>command("image")));
    actions.append(button("概括文字",()=>command("text")),button("移除",()=>manage("mediaDelete")));
    const note=document.createElement("small");
    function hint() {
      note.textContent=(textOnly ? "UTF-8 纯文本按完整行分页。" : "预览、提取和核对仅在中央处理。") + "可说“提取"+label+"第 "+page.value+" 页的字段「金额」”。模型概括需另行确认。";
    }
    hint();
    page.addEventListener("change",() => {hide();hint();});
    box.append(heading,meta,actions,note,preview);
    node.append(box);
  }
}

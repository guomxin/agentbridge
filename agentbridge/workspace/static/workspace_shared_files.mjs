// Only the authenticated page preview endpoint can supply pixels. Never render
// an uploaded PDF, URL, filename or OCR output as HTML.
export function sharedFiles({node,message,document,state,api,getScope,refresh,toast,confirm,executeChatMessage}) {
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
  for (const file of used?.id ? [used] : message.sharedFiles || []) {
    const box = document.createElement("section");
    box.className = "shared-file";
    const label = "第 " + file.number + " 个文件";
    const actions = document.createElement("div");
    const page = used ? null : document.createElement("select");
    const selectedPage = () => used ? file.page : Number(page.value);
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
      if (busy()) return;
      const selection = label+"第 "+selectedPage()+" 页";
      const question = {
        numbers:"核对"+selection+"的数字", literal:"核对"+selection+"的原文", local:"提取"+selection,
        text:"把"+selection+"的文字发给模型", image:"把"+selection+"发给模型"
      }[kind];
      await executeChatMessage(question,undefined,[],undefined,undefined,undefined,undefined,undefined,
        {...state.conversation.context,reply:Math.ceil(message.seq/2),skipMemory:true});
    }
    if (used) {
      const note=document.createElement("small");
      const scope={"text-layer":"仅 PDF 文字层，未核对插图","ocr-regions":"仅本地识别区域","rendered-page":"整页静态渲染图"}[file.coverage];
      note.textContent=label+" · 第 "+file.page+" 页"+(scope ? " · "+scope : "")+(file.model ? " · 模型概括可能省略数字" : "");
      actions.append(note,button("回查原页",()=>manage("mediaPreview")));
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
    actions.append(page,button("预览",()=>manage("mediaPreview")),button("提取文字",()=>command("local")),
      button("核对数字",()=>command("numbers")),
      button("概括页图",()=>command("image")),button("概括文字",()=>command("text")),
      button("移除",()=>manage("mediaDelete")));
    const note=document.createElement("small");
    function hint() {
      note.textContent="预览、提取和核对仅在中央处理。可说“提取"+label+"第 "+page.value+" 页的字段「金额」”。模型概括需另行确认。";
    }
    hint();
    page.addEventListener("change",() => {hide();hint();});
    box.append(heading,meta,actions,note,preview);
    node.append(box);
  }
}

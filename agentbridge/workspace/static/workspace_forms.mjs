import { dayIntent } from "./workspace_today.mjs";
import { isCancellation, cancellationError } from "./workspace_lifecycle.mjs";
import { skillTrialTitle, skillTrialBinding } from "./workspace_skill_trial.mjs";
import { isCurrentOwnOaPendingQuery } from "./workspace_quick_query.mjs";
import { markWorkspaceTiming, reportClientDiagnostic } from "./workspace_performance.mjs";
import { XLSX, sheetEntry, webpEntry } from "./workspace_shared_files.mjs";

const MAX_COMPOSER_IMAGES = 4;
const MAX_COMPOSER_IMAGE_BYTES = 6 * 1024 * 1024;
const MAX_COMPOSER_IMAGES_TOTAL_BYTES = 12 * 1024 * 1024;
const SUPPORTED_COMPOSER_IMAGE_TYPES = new Set([
  "image/jpeg",
  "image/png",
  "image/webp",
]);
const SHARED_TEXT_TYPES = new Set([
  "text/plain",
  "text/markdown",
  "text/csv",
  "application/json",
  "text/yaml",
  "application/yaml",
  "text/tab-separated-values",
  "text/html",
  "text/xml",
  "application/xml",
]);
const SHARED_TEXT_ACCEPT = ".txt,.md,.csv,.json,.yaml,.yml,.log,text/plain,text/markdown,text/csv,application/json,text/yaml";

export function bindComposerKeyboard(form, touch = globalThis.matchMedia?.("(pointer: coarse)")) {
  const input = form.elements.message;
  const send = form.querySelector(".send-button");
  let composing = false;
  input.addEventListener("compositionstart", () => { composing = true; });
  input.addEventListener("compositionend", () => { composing = false; });
  input.addEventListener("blur", () => { composing = false; });
  input.addEventListener("keydown", event => {
    // Some input methods end composition before the confirming keydown.
    if (event.key !== "Enter" || event.defaultPrevented || composing || event.isComposing || event.keyCode === 229) return;
    if (event.shiftKey || event.altKey || (touch?.matches && !event.ctrlKey && !event.metaKey)) return;
    event.preventDefault();
    if (event.repeat || form.inert || input.disabled || input.readOnly || !send || send.disabled) return;
    if (input.required && !input.value.trim()) return;
    if (form.requestSubmit) form.requestSubmit(send);
    else send.click();
  });
}

function supportsPendingQuery(choices) {
  // A legacy composer has no picker. A null directory in the current
  // Workspace means the chosen host and revision have not loaded yet.
  if (choices === undefined) return true;
  if (!choices?.default_instance_id || choices.default_unavailable || !Number.isSafeInteger(choices.revision)) return false;
  const host = choices.items?.find(item => item.instance_id === choices.default_instance_id);
  return host?.selectable === true && (["nanobot", "pi"].includes(host.host_type) ||
    (host.host_type === "openclaw" && host.instance_id === "openclaw-default"));
}

export function createComposer({ document, state, $, toast, getScope, executeChatMessage, queryOaPending, openToday, skillPicker, FileReader = globalThis.FileReader, crypto = globalThis.crypto }) {
  let attachmentGeneration = 0;
  let trialScope = null;
  let quickQueryScope = null;
  let quickQueryRequest = null;

  async function sendPendingQuery(message, form) {
    const scope = getScope();
    scope.assertCurrent();
    if (quickQueryScope !== scope) {
      quickQueryScope = scope;
      quickQueryRequest = null;
      scope.defer(() => {
        if (quickQueryScope === scope) { quickQueryScope = null; quickQueryRequest = null; }
      });
    }
    // A response timeout is uncertain: another send restores this same read.
    const choice = state.hostChoices;
    const request = quickQueryRequest ||= {requestKey: crypto.randomUUID(), userMessage: message,
      ...(choice ? {instanceId:choice.default_instance_id, expectedRevision:choice.revision} : {})};
    const textarea = form.elements.message;
    const controls = [textarea, ...Array.from(form.querySelectorAll?.('button[type="submit"], #workspace-host') || [])];
    const disabled = controls.map(control => Boolean(control.disabled));
    controls.forEach(control => { control.disabled = true; });
    try {
      await queryOaPending(request);
      scope.assertCurrent();
      quickQueryRequest = null;
      if (textarea.value.trim() === request.userMessage) textarea.value = "";
      else toast("已恢复上次查询，当前修改的文字尚未发送。", false, "plain-oa-query-recovered");
    } catch (error) {
      if (error.code === "HOST_REVISION_CONFLICT" && quickQueryRequest === request) quickQueryRequest = null;
      if (!isCancellation(error) && scope.current()) {
        toast(error.message || "查询暂未确认，重新发送可恢复本次查询。", true, "plain-oa-query");
      }
    } finally {
      if (scope.current()) {
        controls.forEach((control, index) => { control.disabled = disabled[index]; });
        textarea.focus?.();
      }
    }
  }
  function renderComposerTrial() {
    const trial = state.composerSkillTrial;
    const shared = Boolean(state.conversation?.activeId);
    const limitsMenu = $("#turn-limits");
    limitsMenu.hidden = !shared || Boolean(trial || state.conversationBlocked);
    if (limitsMenu.hidden) limitsMenu.open = false;
    const card = $("#composer-skill-trial");
    if (skillPicker) $("#composer-skill-picker").hidden = Boolean(trial);
    card.replaceChildren();
    card.hidden = !trial;
    const input = $("#chat-form textarea[name='message']");
    input.maxLength = trial ? 3000 : 20000;
    input.placeholder = trial ? "输入简短的合成材料，例如计划修复登录问题。" : "输入你的任务或问题";
    const attach = $("#attach-image"), picker = $("#image-input");
    attach.hidden = false;
    attach.title = shared ? "添加共享附件，仅保存到本会话" : "添加图片";
    attach.setAttribute("aria-label", shared ? "添加共享附件" : "添加图片");
    picker.accept = shared ? "image/jpeg,image/png,application/pdf" : "image/jpeg,image/png,image/webp";
    if (shared && webpEntry(state)) picker.accept += ",image/webp," + SHARED_TEXT_ACCEPT;
    if (sheetEntry(state)) {
      picker.accept += ",.xlsx," + XLSX;
      attach.title += "。Excel 限 256 KiB、8 张可见工作表、共 200 行数据，无公式。";
    }
    attach.disabled = picker.disabled = Boolean(trial || input.disabled);
    if (shared) attach.setAttribute("aria-disabled", String(attach.disabled));
    if (!trial) return;
    const title = document.createElement("strong");
    title.textContent = `正在试用：${skillTrialTitle(trial)}`;
    const note = document.createElement("p");
    note.textContent = "仅输入合成文字，最多 3000 字；不支持图片。样例保存后仍需人工复核。";
    const cancel = document.createElement("button");
    cancel.type = "button"; cancel.className = "secondary"; cancel.textContent = "取消试用";
    cancel.disabled = Boolean(input.disabled);
    cancel.addEventListener("click", () => clearComposerTrial(trial));
    card.append(title, note, cancel);
  }
  function clearComposerTrial(expected) {
    if (expected && state.composerSkillTrial !== expected) return;
    state.composerSkillTrial = null;
    renderComposerTrial();
  }
  function beginComposerTrial(trial) {
    if (state.conversation?.activeId && (state.hasTurnDraft || state.composerAttachments.length ||
        $("#chat-form textarea[name='message']").value || state.composerSkillChoice))
      return toast("请先处理当前草稿，再试用助手。", true);
    if (state.hostCapabilities && !state.hostCapabilities.includes("skill_trial")) {
      toast("当前宿主尚未开放技能试用。", true);
      return;
    }
    const scope = getScope();
    scope.assertCurrent();
    if (trialScope !== scope) {
      trialScope = scope;
      scope.defer(() => { if (trialScope === scope) { trialScope = null; clearComposerTrial(); } });
    }
    skillPicker?.clear();
    state.composerSkillTrial = {...skillTrialBinding(trial), name: trial.name};
    clearComposerAttachments();
    renderComposerTrial();
    const input = $("#chat-form textarea[name='message']");
    input.value = "";
    input.focus();
  }
  function acceptsFile(item) {
    const mime = normalizedImageType(item);
    return item.type.startsWith("image/") || state.conversation?.activeId && item.type === "application/pdf"
      || state.conversation?.activeId && webpEntry(state) && SHARED_TEXT_TYPES.has(mime)
      || sheetEntry(state) && mime === XLSX;
  }

  async function handleComposerPaste(event) {
    const files = [...(event.clipboardData?.items || [])]
      .filter((item) => item.kind === "file" && acceptsFile(item))
      .map((item) => item.getAsFile())
      .filter(Boolean);
    if (files.length === 0) return;
    event.preventDefault();
    await addComposerFiles(files);
  }

  function handleComposerDragOver(event) {
    if (![...(event.dataTransfer?.items || [])].some(
      (item) => item.kind === "file" && acceptsFile(item),
    )) {
      return;
    }
    event.preventDefault();
    event.currentTarget.classList.add("drag-active");
  }

  function handleComposerDragLeave(event) {
    if (!event.currentTarget.contains(event.relatedTarget)) {
      event.currentTarget.classList.remove("drag-active");
    }
  }

  async function handleComposerDrop(event) {
    event.currentTarget.classList.remove("drag-active");
    const files = [...(event.dataTransfer?.files || [])].filter((file) =>
      acceptsFile(file),
    );
    if (files.length === 0) return;
    event.preventDefault();
    await addComposerFiles(files);
  }

  async function addComposerFiles(fileList) {
    const shared = state.conversation?.activeId;
    if (!shared && state.hostCapabilities && !state.hostCapabilities.includes("attachments")) {
      toast("当前宿主尚未开放图片输入。", true);
      return;
    }
    if (state.composerSkillTrial) {
      toast("短试用仅支持合成文字，请取消试用后再添加图片。", true, "trial-text-only");
      return;
    }
    const scope = getScope();
    const generation = attachmentGeneration;
    const available = MAX_COMPOSER_IMAGES - state.composerAttachments.length;
    if (available <= 0) {
      toast(shared ? "一次最多添加 4 份附件。" : "一次最多添加 4 张图片。", true, "image-limit");
      return;
    }
    const files = [...(fileList || [])];
    const sheetHost = sheetEntry(state);
    if (sheetHost && files.filter(file => normalizedImageType(file) === XLSX).length +
        state.composerAttachments.filter(item => item.mimeType === XLSX).length > 1) {
      toast("每次可添加一份 Excel 工作簿。", true, "image-limit");
      return;
    }
    if (files.length > available) {
      toast(shared ? "一次最多添加 4 份附件。" : "一次最多添加 4 张图片。", true, "image-limit");
    }
    let totalBytes = state.composerAttachments.reduce(
      (total, attachment) => total + Number(attachment.size || 0),
      0,
    );
    for (const file of files.slice(0, available)) {
      const mimeType = normalizedImageType(file);
      const sheet = sheetHost && mimeType === XLSX;
      if (sheet && (!/\.xlsx$/i.test(file.name) || file.name.length > 120 || file.size > 256 * 1024)) {
        toast("请添加一份不超过 256 KiB 的 .xlsx 文件。", true, "image-size");
        continue;
      }
      const webpHost = (mimeType === "image/webp" || SHARED_TEXT_TYPES.has(mimeType)) && webpEntry(state);
      if (shared ? !sheet && !webpHost && !["image/png", "image/jpeg", "application/pdf"].includes(mimeType) : !SUPPORTED_COMPOSER_IMAGE_TYPES.has(mimeType)) {
        toast(shared ? "当前入口不支持这种共享附件。" : "仅支持 JPEG、PNG 和 WebP 图片。", true, "image-type");
        continue;
      }
      if (!file.size || file.size > MAX_COMPOSER_IMAGE_BYTES) {
        toast(shared ? "单份附件不能超过 6 MiB。" : "单张图片不能超过 6 MB。", true, "image-size");
        continue;
      }
      if (totalBytes + file.size > MAX_COMPOSER_IMAGES_TOTAL_BYTES) {
        toast(shared ? "附件总大小不能超过 12 MiB。" : "图片总大小不能超过 12 MB。", true, "image-total-size");
        continue;
      }
      try {
        const attachment = await readComposerImage(file, mimeType, scope, shared);
        if (shared !== state.conversation?.activeId) return;
        scope.assertCurrent();
        if (generation !== attachmentGeneration || state.composerSkillTrial) return;
        if (shared && webpHost && webpHost !== webpEntry(state)) return;
        if (sheet && (sheetHost !== sheetEntry(state) ||
            state.composerAttachments.some(item => item.mimeType === XLSX))) return;
        // Parallel paste/drop events share the same attachment budget.
        const bytes = state.composerAttachments.reduce((total, item) => total + item.size, 0);
        if (state.composerAttachments.length >= MAX_COMPOSER_IMAGES ||
            bytes + file.size > MAX_COMPOSER_IMAGES_TOTAL_BYTES) continue;
        state.composerAttachments.push(attachment);
        totalBytes += file.size;
      } catch (error) {
        if (isCancellation(error)) return;
        toast(error.code === "IMAGE_CONTENT_UNSUPPORTED"
          ? shared ? "附件内容与文件类型不符，请核对后添加。" : "图片内容不是 JPEG、PNG 或 WebP，请重新导出后添加。"
          : "图片读取失败，请重新选择。", true, "image-read");
      }
    }
    renderComposerAttachments();
  }

  function normalizedImageType(file) {
    const supplied = String(file?.type || "").split(";", 1)[0].trim().toLowerCase();
    const name = String(file?.name || "").toLowerCase();
    if (supplied === "image/jpg") return "image/jpeg";
    if (supplied === "text/x-markdown") return "text/markdown";
    if (supplied === "application/x-yaml" || supplied === "text/x-yaml") return "text/yaml";
    if (supplied === "application/vnd.ms-excel" && /\.csv$/.test(name)) return "text/csv";
    if (supplied && supplied !== "application/octet-stream" && supplied !== "text/x-log") return supplied;
    if (/\.jpe?g$/.test(name)) return "image/jpeg";
    if (/\.png$/.test(name)) return "image/png";
    if (/\.pdf$/.test(name)) return "application/pdf";
    if (/\.xlsx$/.test(name)) return XLSX;
    if (/\.webp$/.test(name)) return "image/webp";
    if (/\.(?:txt|log)$/.test(name)) return "text/plain";
    if (/\.md$/.test(name)) return "text/markdown";
    if (/\.csv$/.test(name)) return "text/csv";
    if (/\.json$/.test(name)) return "application/json";
    if (/\.ya?ml$/.test(name)) return "text/yaml";
    if (/\.tsv$/.test(name)) return "text/tab-separated-values";
    if (/\.html?$/.test(name)) return "text/html";
    if (/\.xml$/.test(name)) return "text/xml";
    return supplied === "text/x-log" ? "text/plain" : "";
  }

  function readComposerImage(file, mimeType, scope = getScope(), shared = state.conversation?.activeId) {
    scope.assertCurrent();
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      const release = scope.defer(() => { reader.abort(); reject(cancellationError()); });
      reader.addEventListener("error", () => { release(); reject(reader.error); });
      reader.addEventListener("abort", () => { release(); reject(cancellationError()); });
      reader.addEventListener("load", () => {
        release();
        if (!scope.current()) { reject(cancellationError()); return; }
        const dataUrl = String(reader.result || "");
        const separator = dataUrl.indexOf(",");
        const content = separator >= 0 ? dataUrl.slice(separator + 1) : "";
        if (!content) {
          reject(new Error("image content is empty"));
          return;
        }
        // A file picker's MIME type commonly comes from its suffix. Use the
        // actual signature so a renamed PNG/JPEG remains a valid upload.
        let actualType;
        try {
          const header = atob(content.slice(0, 16));
          if (header.startsWith("\x89PNG\r\n\x1a\n")) actualType = "image/png";
          else if (header.startsWith("\xff\xd8\xff")) actualType = "image/jpeg";
          else if (shared && header.startsWith("%PDF-")) actualType = "application/pdf";
          else if (shared && sheetEntry(state) && header.startsWith("PK\x03\x04")) actualType = XLSX;
          else if (header.startsWith("RIFF") && header.slice(8, 12) === "WEBP") actualType = "image/webp";
          else if (shared && webpEntry(state) && SHARED_TEXT_TYPES.has(mimeType)) {
            const binary = atob(content);
            const bytes = Uint8Array.from(binary, ch => ch.charCodeAt(0));
            const hasBinaryMagic = header.startsWith("%PDF-") || header.startsWith("\x89PNG\r\n\x1a\n")
              || header.startsWith("\xff\xd8\xff") || header.startsWith("PK\x03\x04");
            if (!hasBinaryMagic && !bytes.includes(0)) {
              const decoded = new TextDecoder("utf-8", {fatal: true}).decode(bytes);
              if (decoded.trim()) actualType = mimeType;
            }
          }
        } catch { /* Invalid base64 is rejected like an unsupported signature. */ }
        if (!actualType || (shared && actualType !== mimeType)) {
          const error = new Error("unsupported image content");
          error.code = "IMAGE_CONTENT_UNSUPPORTED";
          reject(error);
          return;
        }
        resolve({
          id: crypto.randomUUID(),
          ...(shared ? {sharedConversation: shared} : {}),
          fileName: String(file.name || "pasted-image").slice(0, 120),
          mimeType: actualType,
          content,
          ...(actualType === XLSX ? {sheetHost:sheetEntry(state)}
            : SHARED_TEXT_TYPES.has(actualType) ? {textHost:webpEntry(state)}
            : {dataUrl:"data:" + actualType + ";base64," + content}),
          size: file.size,
        });
      });
      reader.readAsDataURL(file);
    });
  }

  function renderComposerAttachments() {
    const container = $("#composer-attachments");
    container.replaceChildren();
    state.composerAttachments.forEach((attachment) => {
      const preview = document.createElement("div");
      preview.className = "attachment-preview";
      const shared = Boolean(state.conversation?.activeId);
      const image = document.createElement(shared ? "span" : "img");
      if (shared) {
        preview.className += " shared-file-chip";
        image.textContent = attachment.fileName;
        image.title = attachment.mimeType === XLSX ? "仅在本人确认后读取指定工作表，原件不会发给模型"
          : SHARED_TEXT_TYPES.has(attachment.mimeType) ? "仅保存到本会话，按完整行分页，模型概括需另行确认"
          : "仅保存到本会话，需另选页码才能提取或发给模型";
      } else {
        image.src = attachment.dataUrl;
        image.alt = attachment.fileName;
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "attachment-remove";
      remove.title = `移除 ${attachment.fileName}`;
      remove.setAttribute("aria-label", remove.title);
      remove.textContent = "×";
      remove.addEventListener("click", () => {
        state.composerAttachments = state.composerAttachments.filter(
          (item) => item.id !== attachment.id,
        );
        renderComposerAttachments();
      });
      preview.append(image, remove);
      container.append(preview);
    });
    container.hidden = state.composerAttachments.length === 0;
    const textarea = $("#chat-form textarea[name='message']");
    textarea.required = container.hidden;
    if (state.conversation?.activeId && !container.hidden) {
      const note = document.createElement("span");
      note.className = "shared-file-note";
      note.textContent = "仅保存 24 小时。不会自动发送给模型或 Bot。";
      if (state.composerAttachments.some(item => item.mimeType === XLSX))
        note.textContent = "仅保存 24 小时。支持多表，按 A1、A2 等原坐标显示。本人确认后才提供指定表内容。";
      container.append(note);
    }
  }

  function clearComposerAttachments() {
    attachmentGeneration++;
    state.composerAttachments = [];
    renderComposerAttachments();
  }

  async function sendChat(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const textarea = form.elements.message;
    if (textarea.disabled || form.inert || state.hostChanging || state.hostBlocked || state.conversationBlocked) {
      const reason = state.hostChanging ? "host_changing" :
        state.conversationBlocked ? "conversation_blocked" :
        state.hostBlocked ? "host_blocked" :
        form.inert ? "form_inert" : "textarea_disabled";
      const text = state.hostChanging ? "正在切换宿主，请稍候再发送。" :
        state.conversationBlocked ? "会话状态尚未确认，请刷新后再发送。" :
        state.hostBlocked ? "当前宿主未加入此会话或暂不可用，请切换宿主后再发送。" :
        "当前正在处理上一操作，请稍候再发送。";
      markWorkspaceTiming("send_blocked", {status: reason});
      reportClientDiagnostic({event: "send_blocked", reason});
      toast?.(text, true, "send-blocked");
      return;
    }
    if (state.turnNeedsReview) {
      toast("草稿的原文或事项已变化，请先重新选择。", true);
      return;
    }
    const trial = state.composerSkillTrial;
    const attachments = state.composerAttachments.map((item) => ({ ...item }));
    const message =
      textarea.value.trim() ||
      (attachments.length > 0 ? state.conversation?.activeId ? "上传共享附件" : "请处理附加图片中的内容。" : "");
    if (!message) return;
    const shared = Boolean(state.conversation?.activeId || state.conversation?.create || state.conversation?.capabilities?.unified);
    if (form.querySelector?.("#turn-limits input:checked") && (!shared || trial || attachments.length)) {
      toast("本轮限制仅用于会话文字提问，请移除附件或取消短试用。", true);
      return;
    }
    if (shared && !webpEntry(state) && attachments.some(item => item.mimeType === "image/webp" || SHARED_TEXT_TYPES.has(item.mimeType))) {
      toast("当前入口不支持共享 WebP 图片或文本附件，请返回原入口或移除后重新选择。", true);
      return;
    }
    if (attachments.some(item => item.mimeType === XLSX && (!sheetEntry(state) || sheetEntry(state) !== item.sheetHost))) {
      toast("请返回选择表格的网页入口，或移除后重新选择。", true);
      return;
    }
    if (attachments.some(item => (item.sharedConversation || null) !== (state.conversation?.activeId || null))) {
      toast("附件所属会话已改变，请移除后重新选择。", true);
      return;
    }
    if (trial && (attachments.length || message.length > 3000)) {
      toast(attachments.length ? "短试用不支持图片，请移除图片。" : "短试用材料不能超过 3000 字。", true, "trial-material");
      return;
    }
    if (trial) {
      await executeChatMessage(message, form, [], {...trial}, () => {
        if (state.composerSkillTrial !== trial) return;
        clearComposerTrial(trial);
        if (textarea.value.trim() === message) textarea.value = "";
      }, () => clearComposerTrial(trial));
      return;
    }
    // A deliberate choice (including opting out) belongs to this exact message.
    // Local shortcuts would consume it without ever validating that choice.
    if (state.composerSkillChoice) {
      if (!skillPicker.ready()) return;
      const choice = {...state.composerSkillChoice};
      skillPicker.clear();
      textarea.value = "";
      clearComposerAttachments();
      await executeChatMessage(message, form, attachments, undefined, undefined, undefined, undefined, choice);
      return;
    }
    const intent = !shared && openToday && !attachments.length && dayIntent(message);
    if (intent) {
      textarea.value = "";
      await openToday(intent);
      return;
    }
    if (!shared && queryOaPending && !attachments.length && isCurrentOwnOaPendingQuery(message)
        && (quickQueryRequest || supportsPendingQuery(state.hostChoices))) {
      await sendPendingQuery(message, form);
      return;
    }
    textarea.value = "";
    clearComposerAttachments();
    await executeChatMessage(message, form, attachments);
  }

  return { handleComposerPaste, handleComposerDragOver, handleComposerDragLeave, handleComposerDrop, addComposerFiles, normalizedImageType, readComposerImage, renderComposerAttachments, clearComposerAttachments, beginComposerTrial, clearComposerTrial, renderComposerTrial, sendChat };
}

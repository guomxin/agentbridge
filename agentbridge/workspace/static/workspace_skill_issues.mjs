import {isCancellation} from './workspace_lifecycle.mjs';

const progress = {new:"待作者查看", working:"作者处理中", dismissed:"作者暂不处理", fixed:"作者已标记修复"};

// The member controls consent. The author receives a separate projection;
// neither the original comment nor a pointer to it becomes an evaluation case.
export function issuePanel({document, root, api, scope, draft, skillId, reuse}) {
  const element = (tag, text = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  };
  const button = (label, action) => {
    const node = element("button", label);
    node.type = "button";
    node.className = "secondary";
    node.onclick = action;
    return node;
  };
  const panel = element("details"), status = element("p"), items = element("div"), page = element("div");
  panel.className = "skill-issues";
  status.setAttribute("role", "status");
  page.className = "draft-actions";
  const target = draft ? {draft_id:draft.draft_id, expected_revision:draft.revision} : {};
  const current = () => scope.current() && panel.isConnected !== false;
  const send = body => api("/api/skill-issues", {method:"POST", csrf:true, scope, body});
  let offset = 0, busy = false;
  async function run(task) {
    if (busy || !current()) return;
    busy = true;
    status.textContent = "正在核对…";
    panel.setAttribute("aria-busy", "true");
    try {
      await task();
    } catch (e) {
      if (current() && !isCancellation(e)) status.textContent = e.message + " 请刷新进度核对。";
    } finally {
      busy = false;
      panel.setAttribute("aria-busy", "false");
    }
  }
  const label = row => `版本 ${row.version} · 模式 ${row.profile} · ${row.summary}`;
  const outcome = row => progress[row.state] + (row.fixed_version ? ` · 版本 ${row.fixed_version}，效果待验证` : "");

  function member(node, row) {
    node.append(element("strong", row.name), element("p", new Date(row.created_at).toLocaleString()));
    if (row.shared) {
      node.append(element("p", label(row.shared)), element("p", outcome(row.shared)));
      return;
    }
    node.append(element("p", `版本 ${row.version} · 模式 ${row.profile} · 私密，未共享`));
    const select = element("select"), review = element("div");
    select.setAttribute("aria-label", "选择要共享的分类");
    for (const [key, summary] of Object.entries(row.options)) {
      const option = element("option", summary);
      option.value = key;
      select.append(option);
    }
    select.value = Object.keys(row.options)[0];
    const cancel = () => {review.replaceChildren();select.disabled = preview.disabled = false;};
    const preview = button("预览共享内容", () => run(async () => {
      const category = select.value;
      const result = await send({action:"preview", feedback_id:row.feedback_id, category});
      if (!current()) return;
      if (category !== select.value) { status.textContent = "分类已改变，请重新预览。"; return; }
      select.disabled = preview.disabled = true;
      const share = button("确认只共享以上摘要", () => run(async () => {
        // If the response is lost, this preview can no longer be canceled
        // as if nothing happened. Refresh the receipt before continuing.
        review.replaceChildren(element("p", "正在确认共享状态。如无回执，请刷新进度核对。"));
        const shared = await send({action:"share", preview_id:result.preview_id, confirmed:true});
        if (!current()) return;
        node.replaceChildren();
        member(node, {...row, shared});
        status.textContent = "已共享分类摘要。可在这里刷新查看处理进度。";
      }));
      review.replaceChildren(element("p", "作者将看到下列内容"), element("strong", label(result.summary)),
        element("p", "不发送姓名、说明原文、对话或任务信息。成员较少时，作者可能根据版本和模式推测来源。"),
        share, button("取消，保持私密", () => {if (!busy) {cancel();status.textContent = "未共享。";}}));
      status.textContent = "预览尚未共享。";
    }));
    node.append(select, preview, review);
  }

  function author(node, row) {
    node.append(element("strong", label(row)), element("p", outcome(row)));
    const change = (title, state) => button(title, () => run(async () => {
      const saved = await send({action:"handle", ...target, issue_id:row.issue_id,
        expected_issue_revision:row.revision, state, ...(state === "fixed" ? {fixed_version:row.fix_candidate} : {})});
      if (!current()) return;
      node.replaceChildren();
      author(node, saved);
      status.textContent = "处理进度已更新，反馈者可查看。";
    }));
    if (row.state === "new") node.append(change("开始处理", "working"));
    if (row.state === "dismissed") node.append(change("继续处理", "working"));
    if (row.state === "working") {
      node.append(button("转为回归用例", () => {
        if (!busy && current()) reuse([row.example], `来自共享分类“${row.summary}”的合成题。请按方法修改问题和断言，保存待测题并评测后可固定为常用回归题。`);
      }));
      if (row.fix_candidate) node.append(change(`标记在 ${row.fix_candidate} 修复`, "fixed"));
      else node.append(element("p", "发布内容有变化的后续版本后，可刷新并关联修复版本。"));
    }
    if (["new","working"].includes(row.state)) node.append(change("暂不处理", "dismissed"));
  }

  const load = next => run(async () => {
    const result = await send({action:draft ? "inbox" : "mine", ...target,
      ...(skillId ? {skill_id:skillId} : {}), offset:next});
    if (!current()) return;
    offset = next;
    items.replaceChildren();
    for (const row of result.items) {
      const node = element("section");
      (draft ? author : member)(node, row);
      items.append(node);
    }
    page.replaceChildren();
    if (offset) page.append(button("上一页", () => load(offset - 20)));
    if (result.has_more) page.append(button("下一页", () => load(offset + 20)));
    status.textContent = result.items.length ? `第 ${offset + 1} 至 ${offset + result.items.length} 条` :
      draft ? "暂未收到共享反馈。" : "暂无可共享反馈。仅限仍分配给你的其他作者已发布助手。";
  });
  panel.append(element("summary", draft ? "成员主动共享的反馈" : "向作者共享反馈与查看进度"),
    element("p", draft ? "只显示成员确认的分类摘要。处理进度和修复版本将向反馈者显示。" :
      "反馈默认私密。可单独预览并确认把固定分类摘要共享给作者。"),
    button("刷新进度", () => load(0)), status, items, page);
  panel.ontoggle = () => { if (panel.open) return load(0); };
  root.append(panel);
  return panel;
}

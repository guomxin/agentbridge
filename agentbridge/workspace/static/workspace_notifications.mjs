import {reconcileChildren} from './workspace_dom.mjs';

// The account scope survives host switches. No message text or state is stored in the browser.
const stamp = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',
  month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
const labels = {log:'泰华工作日志', digest:'OA 每日简报', watch:'OA 关注变化', system:'账号提醒',
  observation:'OA 样本提醒'};
const feeds = {digest:'每日简报', log:'工作提醒', watch:'业务通知'};
const dated = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',year:'numeric',
  month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
function valid(item) {
  return item && Object.hasOwn(labels, item.kind) && typeof item.read === 'boolean' &&
    /^[a-f0-9]{64}$/.test(item.id) && Number.isFinite(Date.parse(item.at)) &&
    (item.kind !== 'watch' || item.watchId) &&
    (item.kind !== 'observation' || (item.detail === true && typeof item.title === 'string' && item.title)) &&
    (item.kind !== 'system' || ['oa','taihua'].includes(item.system));
}

export function createNotifications({document, $, request, navigate, toast, queryDigest}) {
  const bell = $('#inbox-open'), count = $('#inbox-count'), panel = $('#inbox-panel');
  const list = $('#inbox-list'), status = $('#inbox-status'), all = $('#inbox-read');
  const filter = $('#inbox-filter'), retry = $('#inbox-retry');
  let scope, items = [], limited = false, pending = false, writing = false, onlyUnread = false;
  let loaded = false, failed = false, rows = new Map();

  function node(tag, text) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    return el;
  }

  const heading = $('#inbox-heading'), page = node('section'), counts = {};
  page.className = 'service-page'; page.hidden = true; panel.append(page);
  let pageScope, visibility, activeAlert;
  function action(label, run) {
    const button = node('button', label);
    button.type = 'button'; button.className = 'secondary';
    button.addEventListener('click', run);
    return button;
  }

  const directory = node('details');
  directory.open = false;
  const summary = node('summary');
  const summaryLabel = node('span', '定时与通知');
  const summaryTotal = node('span');
  summaryTotal.className = 'streams-total';
  summaryTotal.hidden = true;
  summary.append(summaryLabel, summaryTotal);
  directory.append(summary);
  for (const [key,label] of Object.entries(feeds)) {
    const button = action(label, () => historyPage(key));
    counts[key] = node('span'); button.append(counts[key]);
    button.setAttribute('aria-haspopup','dialog');
    directory.append(button);
  }
  $('#service-streams').replaceChildren(directory);

  function closePage() {
    pageScope?.dispose(); pageScope = null; activeAlert = null;
    page.replaceChildren(); page.hidden = true;
    panel.dataset.service = 'false'; heading.textContent = '通知中心';
  }
  function closePanel() {
    closePage();
    if (panel.open) panel.close();
  }
  function openPage(title) {
    closePage();
    pageScope = scope.replace('service-page');
    heading.textContent = title; panel.dataset.service = 'true';
    page.hidden = false; page.scrollTop = 0;
    page.append(node('p','正在读取…'));
    if (!panel.open) panel.showModal();
    return pageScope;
  }

  async function historyPage(feed, cursors = []) {
    if (!scope?.current() || !Object.hasOwn(feeds,feed)) return;
    const op = openPage(feeds[feed]), cursor = cursors.at(-1);
    try {
      const url = '/api/notifications?feed=' + feed + (cursor ? '&before=' + cursor : '');
      const data = await request(url, op, {timeoutMs:12000});
      if (!op.current() || !panel.open) return;
      if (visibility && data.visibility !== visibility) throw Error();
      if (!Array.isArray(data.items) || data.items.some(item => !valid(item) || item.kind !== feed)) throw Error();
      const nav = node('div'); nav.className = 'service-actions';
      if (cursor) nav.append(action('上一页', () => historyPage(feed,cursors.slice(0,-1))));
      if (data.hasMore && data.items.length)
        nav.append(action('下一页', () => historyPage(feed,[...cursors,data.items.at(-1).id])));
      const records = data.items.map(item => row(item, cursors));
      page.replaceChildren(node('p', records.length ? '历史记录 · 北京时间' : '暂无可查看的记录'), ...records, nav);
    } catch {
      if (op.current()) page.replaceChildren(node('p','当前记录不可用，请重新打开。'));
    }
  }

  async function detail(item, cursors) {
    const op = openPage(labels[item.kind]);
    if (item.kind === 'system') activeAlert = item.id;
    try {
      const data = await request('/api/notifications?detail=' + item.id, op, {timeoutMs:12000});
      if (!op.current() || !panel.open) return;
      if (visibility && data.visibility !== visibility) throw Error();
      const record = data.item;
      if (!valid(record) || record.id !== item.id || record.kind !== item.kind ||
          typeof record.text !== 'string' || !record.text) throw Error();
      const back = action(cursors ? '返回历史记录' : '返回通知中心', () =>
        cursors ? historyPage(record.kind, cursors) : closePage());
      const controls = node('div'); controls.className = 'service-actions';
      const perform = async run => {
        if (!op.current()) return;
        const current = scope;
        closePanel();
        try { await run(); }
        catch { if (current.current()) toast('当前操作不可用，请刷新后重试。', true); }
      };
      const titles = {digest:'查看今日清单',watch:'查看最新关注状态',log:'查看今天的日志提醒设置',system:'检查登录状态'};
      if (Object.hasOwn(titles, record.kind))
        controls.append(action(titles[record.kind], () => perform(() => navigate(item))));
      if (!cursors && record.kind in feeds)
        controls.append(action('进入' + feeds[record.kind], () => historyPage(record.kind)));
      controls.append(action('复制全文', async () => {
        try {
          if (!globalThis.navigator?.clipboard?.writeText) throw Error();
          await globalThis.navigator.clipboard.writeText(record.text);
          toast('已复制通知全文。');
        } catch {
          toast('当前浏览器不支持自动复制，请手动选中复制。', true);
        }
      }));
      const body = node('article', record.text);
      page.replaceChildren(back, node('p',dated.format(new Date(record.at)) + ' · 北京时间'), body);
      if (record.kind === 'digest' && queryDigest && record.numbers?.length) {
        const choices = node('div'); choices.className = 'service-actions';
        for (const n of record.numbers) {
          if (!Number.isSafeInteger(n) || n < 1 || n > 100) throw Error();
          choices.append(action('核对第 ' + n + ' 项', () => perform(() => queryDigest(item,n))));
        }
        page.append(node('p','选择后在当前会话查询最新待办并核对原项，不会直接办理。'), choices);
      }
      page.append(controls);
      back.focus();
      if (!record.read && op.current() && panel.open && document.visibilityState !== 'hidden')
        await sync([record.id], record.kind in feeds ? record.kind : undefined);
    } catch {
      if (op.current()) page.replaceChildren(node('p','当前内容不可用，请重新打开通知列表。'));
    }
  }

  function row(item, cursors) {
    const button = node('button');
    button.className = 'inbox-row'; button.type = 'button';
    button.dataset.kind = item.kind;
    const head = node('span'), time = node('time', (cursors ? dated : stamp).format(new Date(item.at)));
    time.dateTime = item.at;
    head.append(node('strong', labels[item.kind]), time);
    const description = item.kind === 'log' ? '核验时未查到当天的日志记录。如无需填报，可忽略。'
      : item.kind === 'digest' ? '查看生成时的待办与关注变化。'
      : item.kind === 'observation' ? item.title + '的样本已达到复核要求。'
      : item.kind === 'system' ? (item.system === 'oa' ? 'OA' : '泰华') +
        (item.reason === 'access' ? ' 读取权限已变更。' : item.reason === 'deferred' ? ' 连接待核验。'
          : item.reason === 'quarantined' ? ' 登录身份需核对。' : ' 登录已失效。')
      : (item.ended ? '流程结束 · ' : '流程有变化 · ') + (item.title || '查看关注事项');
    button.append(head, node('span', description), node('small', item.detail ? '查看详情 →' : item.kind === 'watch' ? '查看关注事项 →' : '打开今日清单 →'));
    button.addEventListener('click', async () => {
      const current = scope;
      if (!current?.current() || writing || !panel.open || (!cursors && failed)) return;
      if (item.detail) return detail(item,cursors);
      panel.close();
      try {
        if (await navigate(item) && current.current() && !item.read) await sync([item.id]);
      } catch {
        if (current.current()) toast('未能打开对应事项，请刷新通知中心。', true);
      }
    });
    return button;
  }

  function render() {
    const unread = items.filter(x => !x.read).length;
    let feedUnread = 0;
    for (const [key, counter] of Object.entries(counts)) {
      const n = items.filter(i => i.kind === key && !i.read).length;
      feedUnread += n;
      counter.textContent = n ? String(n) : '';
      counter.hidden = !n;
      counter.setAttribute('aria-label', '通知中心未读 ' + n + ' 条');
    }
    summaryTotal.textContent = feedUnread ? String(feedUnread) : '';
    summaryTotal.hidden = !feedUnread;
    const badge = failed ? '!' : String(unread);
    if (count.textContent !== badge) count.textContent = badge;
    count.hidden = !failed && !unread;
    const label = failed ? '通知中心，暂时无法更新' : '通知中心' + (unread ? '，' + unread + ' 条未读' : '');
    bell.setAttribute('aria-label', label); bell.title = label;
    list.hidden = filter.disabled = false;
    all.disabled = writing || !unread || failed;
    filter.setAttribute('aria-pressed', String(onlyUnread));
    retry.hidden = !failed;
    const visible = items.filter(x => !onlyUnread || !x.read);
    const description = failed ? '通知未能同步，请重新读取。' : !loaded ? '正在读取通知…'
      : !items.length ? '近 30 天暂无通知' : !visible.length ? '当前列表已全部读完'
      : unread + ' 条未读 · ' + (limited ? '仅显示最新 100 条' : '近 30 天') + ' · 北京时间';
    if (status.textContent !== description) status.textContent = description;
    const keep = new Map();
    for (const item of visible) {
      const previous = rows.get(item.id);
      const key = JSON.stringify(item);
      const button = previous?.key === key ? previous.button : row(item);
      button.dataset.read = String(item.read);
      button.setAttribute('aria-description', item.read ? '已读' : '未读');
      keep.set(item.id, {button, key});
    }
    reconcileChildren(list, [...keep.values()].map(value => value.button));
    rows = keep;
  }

  async function sync(ids, feed) {
    const current = scope;
    if (!current?.current() || writing || (pending && !ids)) return;
    // Starting a write invalidates any older in-flight GET.
    const op = current.replace('inbox-sync');
    pending = true; writing = Boolean(ids);
    if (writing) all.disabled = true;
    try {
      const data = await request(ids ? '/api/notifications/read' : '/api/notifications', op,
        {timeoutMs:12000, ...(ids ? {method:'POST', csrf:true, body:feed ? {ids,feed} : {ids}} : {})});
      if (!op.current()) return;
      const next = [...(data.alerts || []), ...data.items].slice(0,100);
      if (!Array.isArray(data.items) || next.some(x => !valid(x))) throw new Error('Invalid inbox');
      if ((visibility && visibility !== data.visibility) ||
          (activeAlert && !data.alerts?.some(x => x.id === activeAlert))) closePage();
      visibility = data.visibility;
      items = next; limited = data.hasMore || data.items.length + (data.alerts?.length || 0) > 100;
      loaded = true; failed = false;
    } catch {
      if (!op.current()) return;
      failed = true; items = []; closePage();
      if (ids && !panel.open) toast('已读状态未确认，请重新打开通知中心。', true);
    } finally {
      if (op.current()) { pending = writing = false; render(); }
    }
  }

  function reset() {
    scope?.dispose(); scope = null; visibility = undefined;
    loaded = failed = pending = writing = onlyUnread = limited = false;
    closePanel();
    items = []; render();
  }
  bell.addEventListener('click', () => {
    if (!scope?.current()) return;
    if (!panel.open) {
      // Do not flash cached titles after a permission or account change.
      list.hidden = true;
      status.textContent = '正在读取通知…';
      all.disabled = filter.disabled = true;
      panel.showModal();
    }
    return sync();
  });
  $('#inbox-close').addEventListener('click', closePanel);
  panel.addEventListener('close', () => { if (!panel.open) closePage(); });
  all.addEventListener('click', () => {
    const ids = items.filter(x => !x.read).map(x => x.id);
    if (ids.length) return sync(ids);
  });
  retry.addEventListener('click', () => sync());
  filter.addEventListener('click', () => { onlyUnread = !onlyUnread; render(); });
  return {reset, refresh:() => sync(), start(parent) {
    reset(); scope = parent.child();
    scope.interval(() => { if (document.visibilityState !== 'hidden') return sync(); }, 15000);
    return sync();
  }};
}

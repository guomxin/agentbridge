import {reconcileChildren} from './workspace_dom.mjs';

// The account scope survives host switches. No message text or state is stored in the browser.
const stamp = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',
  month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
const labels = {log:'泰华工作日志', digest:'OA 每日简报', watch:'OA 关注变化'};

export function createNotifications({document, $, request, navigate, toast}) {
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

  function row(item) {
    const button = node('button');
    button.className = 'inbox-row'; button.type = 'button';
    const head = node('span'), time = node('time', stamp.format(new Date(item.at)));
    time.dateTime = item.at;
    head.append(node('strong', labels[item.kind]), time);
    const description = item.kind === 'log' ? '核验时未查到当天的日志记录。如无需填报，可忽略。'
      : item.kind === 'digest' ? '当日简报已生成，可前往今日清单核对待办与关注变化。'
      : (item.ended ? '流程结束 · ' : '流程有变化 · ') + (item.title || '查看关注事项');
    button.append(head, node('span', description), node('small', item.kind === 'watch' ? '查看关注事项 →' : '打开今日清单 →'));
    button.addEventListener('click', async () => {
      const current = scope;
      if (!current?.current() || writing || failed) return;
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

  async function sync(ids) {
    const current = scope;
    if (!current?.current() || writing || (pending && !ids)) return;
    // Starting a write invalidates any older in-flight GET.
    const op = current.replace('inbox-sync');
    pending = true; writing = Boolean(ids);
    if (writing) all.disabled = true;
    try {
      const data = await request(ids ? '/api/notifications/read' : '/api/notifications', op,
        {timeoutMs:12000, ...(ids ? {method:'POST', csrf:true, body:{ids}} : {})});
      if (!op.current()) return;
      if (!Array.isArray(data.items) || data.items.some(x => !x || !Object.hasOwn(labels, x.kind)
          || typeof x.read !== 'boolean' || !/^[a-f0-9]{64}$/.test(x.id) || !Number.isFinite(Date.parse(x.at))
          || (x.kind === 'watch' && !x.watchId))) throw new Error('Invalid inbox');
      items = data.items; limited = data.hasMore; loaded = true; failed = false;
    } catch {
      if (!op.current()) return;
      failed = true; items = [];
      if (ids && !panel.open) toast('已读状态未确认，请重新打开通知中心。', true);
    } finally {
      if (op.current()) { pending = writing = false; render(); }
    }
  }

  function reset() {
    scope?.dispose(); scope = null;
    loaded = failed = pending = writing = onlyUnread = limited = false;
    if (panel.open) panel.close();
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
  $('#inbox-close').addEventListener('click', () => panel.close());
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

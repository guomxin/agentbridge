import {isCancellation} from './workspace_lifecycle.mjs';

const path = '/api/taihua-log-reminder';
const unavailable = '__unavailable__';
const validTime = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23',
});
const stamp = value => {
  const ms = typeof value === 'string' && /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? clock.format(ms) : '';
};
const outcomes = {
  published:'当日未查到记录，已生成提醒', recorded:'当日已有工作日志，未提醒',
  incomplete:'日志未取全，未发送提醒', permission_unavailable:'本人日志查询或后台核验权限不可用',
  session_unavailable:'泰华登录不可用，请重新登录', endpoint_unavailable:'原接收渠道不可用，请核对设置',
  failed:'核验失败，无法确认当日记录',
};
const deliveries = {pending:'待发送', sent:'已发送', unknown:'发送结果未知，请先核对私聊', failed:'发送失败', canceled:'已取消'};
const pauseReasons = {
  permission_unavailable:'需重新授权', session_unavailable:'泰华登录需确认', endpoint_unavailable:'原接收渠道不可用',
};

export function createLogReminder({document, $, request}) {
  const field = name => $('#log-reminder-' + name);
  const details = field('settings'), summary = field('summary'), form = field('form');
  const enabled = field('enabled'), allowed = field('allowed'), time = field('time');
  const workspace = field('workspace'), telegram = field('telegram'), note = field('telegram-note');
  const runs = field('runs'), status = field('status'), save = field('save'), reload = field('reload');
  let scope, saved, baseline, busy, needsRead;
  const values = () => ({enabled:enabled.checked, backgroundAllowed:allowed.checked,
    time:time.value, workspace:workspace.checked, telegramEndpointId:telegram.value || null});
  const edited = () => baseline && Object.entries(values()).some(([key, value]) => value !== baseline[key]);
  const available = id => id !== unavailable && saved.telegramOptions.some(item => item.id === id);
  const paused = () => saved.enabled && (!saved.canConfigure || !saved.backgroundAllowed
    || (!saved.nextRunAt && saved.lastStatus === 'permission_unavailable'));

  function controls() {
    const stopping = saved?.enabled && !enabled.checked;
    const locked = busy || needsRead || !saved;
    form.hidden = !saved || !saved.enabled && !saved.canConfigure;
    form.setAttribute('aria-busy', String(Boolean(busy)));
    enabled.disabled = locked || !saved.canConfigure && !saved.enabled;
    allowed.disabled = time.disabled = workspace.disabled = locked || !saved.canConfigure || !enabled.checked;
    telegram.disabled = workspace.disabled || !saved.telegramOptions.length && !telegram.value;
    save.disabled = locked || !edited() || !stopping && (!saved.canConfigure || !enabled.checked || !allowed.checked);
    save.textContent = stopping ? '关闭提醒并撤销授权' : saved?.enabled ? '保存设置' : '开启提醒';
    reload.disabled = Boolean(busy);
    reload.hidden = !needsRead;
    note.textContent = saved && telegram.value && !available(telegram.value)
      ? '原私聊已不可用。请重新选择，或取消发送到 Telegram。'
      : saved && !saved.telegramOptions.length ? '当前没有已绑定的本人 Telegram 私聊。' : '';
    const destination = telegram.closest?.("label");
    const hidden = !saved?.telegramOptions?.length && !telegram.value;
    if (destination) destination.hidden = hidden;
    telegram.hidden = hidden;
    note.hidden = hidden || !note.textContent;
  }

  function option(id, label, disabled = false) {
    const item = document.createElement('option');
    item.value = id; item.textContent = label; item.disabled = disabled;
    return item;
  }

  function show(value) {
    const target = value?.telegramEndpointId;
    if (!Number.isSafeInteger(value?.version) || value.version < 0 || !validTime.test(value.time)
        || !['enabled','workspace','backgroundAllowed','canConfigure'].every(key => typeof value[key] === 'boolean')
        || !(target === null || typeof target === 'string' && target)
        || !Array.isArray(value.telegramOptions)
        || !value.telegramOptions.every(item => typeof item?.id === 'string' && item.id && item.id !== unavailable
          && typeof item.label === 'string')) {
      throw new Error('Invalid reminder settings');
    }
    saved = value;
    const stale = target && (!available(target) || !value.telegramAvailable);
    const options = [option('', '不发送到 Telegram')];
    // Never fall back to a different chat, even when it has the same label.
    if (stale) options.push(option(unavailable, '原私聊已不可用', true));
    for (const item of saved.telegramOptions) options.push(option(item.id, item.label));
    telegram.replaceChildren(...options);
    telegram.value = stale ? unavailable : target || '';
    enabled.checked = value.enabled;
    allowed.checked = value.enabled && !paused();
    time.value = value.time;
    workspace.checked = value.workspace;
    baseline = values();

    const next = stamp(value.nextRunAt), last = stamp(value.lastRunAt), checked = stamp(value.lastCheckedAt);
    const issue = stale ? '原私聊不可用' : value.telegramStatus === 'unknown' ? '私聊发送结果未知'
      : value.telegramStatus === 'failed' ? '私聊发送失败' : '';
    summary.dataset.attention = String(paused() || Boolean(value.enabled && issue));
    summary.textContent = paused() ? '已暂停 · ' + (pauseReasons[value.lastStatus] || '需重新授权') : value.enabled
      ? ['每天 ' + value.time + '（北京时间）', issue].filter(Boolean).join(' · ') : '已关闭';
    runs.textContent = [
      !paused() && value.enabled && next && '下次核验 ' + next,
      checked && '最近核验 ' + checked,
      last && '上次执行 ' + last,
      (next || last || checked) && '北京时间',
      !paused() && value.lastStatus && (outcomes[value.lastStatus] || '结果待核对'),
      value.telegramStatus && 'Telegram ' + (deliveries[value.telegramStatus] || '状态待核对'),
    ].filter(Boolean).join(' · ');
    runs.hidden = !runs.textContent;
    status.textContent = !value.canConfigure ? '缺少本人日志查询或后台核验权限，请联系管理员。' +
      (value.enabled ? '仍可关闭提醒并撤销授权。' : '')
      : paused() ? (outcomes[value.lastStatus] || '原授权已失效') + '。请重新勾选后台读取授权并保存。' : '';
  }

  function clear() {
    saved = baseline = null;
    enabled.checked = allowed.checked = workspace.checked = false;
    telegram.replaceChildren();
    time.value = telegram.value = summary.textContent = runs.textContent = status.textContent = '';
    summary.dataset.attention = 'false';
    runs.hidden = true;
  }

  // Only the explicit form submission supplies a body. A lost response requires a
  // fresh read before another write, even when the user leaves and reopens Today.
  async function sync(body) {
    const owner = scope;
    if (!owner?.current() || busy) return;
    busy = true;
    controls();
    if (body) status.textContent = '正在保存提醒设置…';
    else if (!saved) summary.textContent = '正在读取设置…';
    try {
      const value = await request(path, owner, {timeoutMs:15000, ...(body ? {method:'POST', csrf:true, body} : {})});
      if (!owner.current() || owner !== scope) return;
      if (body && (value?.enabled !== body.enabled || value.version <= body.expectedVersion)) {
        throw new Error('Unconfirmed reminder settings');
      }
      show(value);
      needsRead = false;
      if (body && !value.enabled) status.textContent = '已关闭提醒并撤销后台读取授权。';
      else if (body && !paused()) status.textContent = '提醒设置已保存。';
    } catch (error) {
      if (!owner.current() || owner !== scope || isCancellation(error)) return;
      clear();
      needsRead = true;
      summary.dataset.attention = 'true';
      summary.textContent = body ? '保存结果待确认' : '设置暂不可用';
      status.textContent = error?.status === 401 ? '登录已失效，请重新登录。'
        : error?.status === 403 ? '当前权限不可用，请核对权限后重新读取设置。'
        : error?.code === 'REMINDER_SESSION' ? '请先确认本人泰华登录有效，再重新读取设置。'
        : error?.code === 'REMINDER_TELEGRAM' ? '所选 Telegram 私聊已不可用，请重新读取设置并选择接收渠道。'
        : error?.status === 409 ? '设置或私聊绑定已变化，请重新读取后确认。'
        : body ? '保存结果未确认，请重新读取设置。' : '暂时无法读取提醒设置，请重试。';
    } finally {
      if (owner === scope && owner.current()) { busy = false; controls(); }
    }
  }

  form.addEventListener('input', event => {
    if (!saved || busy || needsRead) return;
    if (event.target === enabled && !enabled.checked) allowed.checked = false;
    if (event.target === allowed && !allowed.checked) enabled.checked = false;
    status.textContent = saved.enabled && !enabled.checked ? '保存后将撤销后台读取授权，时间和渠道恢复默认设置。'
      : enabled.checked && !allowed.checked ? '请单独勾选后台读取授权。' : '';
    controls();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!scope?.current() || busy || needsRead || !saved || save.disabled) return;
    const draft = values();
    const warn = (text, control) => { status.textContent = text; control.focus(); };
    if (!draft.enabled && saved.enabled) {
      return sync({enabled:false, backgroundAllowed:false, time:saved.time, workspace:saved.workspace,
        telegramEndpointId:saved.telegramEndpointId, expectedVersion:saved.version});
    }
    if (!saved.canConfigure || !draft.enabled) return;
    if (!draft.backgroundAllowed) return warn('请明确允许后台读取本人当日的泰华工作日志。', allowed);
    if (!validTime.test(draft.time)) return warn('请选择有效的核验时间。', time);
    if (draft.telegramEndpointId && !available(draft.telegramEndpointId)) {
      return warn('请重新选择可用的本人私聊，或取消发送到 Telegram。', telegram);
    }
    if (!draft.workspace && !draft.telegramEndpointId) return warn('请至少选择一个接收渠道。', workspace);
    return sync({...draft, expectedVersion:saved.version});
  });
  reload.addEventListener('click', () => sync());

  function deactivate() {
    scope = null;
    busy = needsRead = false;
    details.open = false;
    clear(); controls();
  }
  deactivate();
  return {
    activate(parent) { scope = parent; return sync(); },
    refresh() { if (!edited()) return sync(); },
    deactivate,
  };
}

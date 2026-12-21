import test from 'node:test';
import assert from 'node:assert/strict';
import {createLogReminder} from '../agentbridge/workspace/static/workspace_log_reminder.mjs';
import {createLifecycle} from '../agentbridge/workspace/static/workspace_lifecycle.mjs';
import {workspaceViewPath} from '../agentbridge/workspace/static/workspace_request.mjs';
import {createDocument} from './workspace_dom_fixture.mjs';

const path = '/api/taihua-log-reminder';
const settings = (changes = {}) => ({
  enabled:false, backgroundAllowed:false, time:'17:30', workspace:true, telegramEndpointId:null,
  telegramAvailable:false, telegramOptions:[{id:'paired', label:'本人 Telegram 私聊'}],
  canConfigure:true, version:0, nextRunAt:null, lastRunAt:null, lastCheckedAt:null, lastStatus:null, telegramStatus:null,
  ...changes,
});
const active = changes => settings({enabled:true, backgroundAllowed:true, version:3, nextRunAt:'2026-12-12T09:30:00Z', ...changes});

function harness(t, respond) {
  const lifecycle = createLifecycle(), document = createDocument(), nodes = new Map(), calls = [];
  t.after(() => lifecycle.dispose());
  const $ = key => {
    if (!nodes.has(key)) nodes.set(key, document.createElement('div'));
    return nodes.get(key);
  };
  const node = name => $('#log-reminder-' + name);
  const reminder = createLogReminder({document, $, request:(url, scope, options) => {
    assert.equal(url, path);
    assert.ok(scope.current());
    calls.push(options);
    return respond(options);
  }});
  let scope = lifecycle.scope();
  return {
    calls, node, document, reminder,
    open:() => reminder.activate(scope),
    edit(name, value) {
      const target = node(name);
      assert.equal(target.disabled, false, name + ' should be editable');
      target[typeof value === 'boolean' ? 'checked' : 'value'] = value;
      node('form').events.input({target});
    },
    submit:() => node('form').events.submit({preventDefault(){}}),
    reload:() => node('reload').events.click(),
    replaceAccount() { scope.dispose(); reminder.deactivate(); scope = lifecycle.scope(); },
  };
}

test('opening and refreshing only read settings, then two separate choices enable one versioned request', async t => {
  let resolve;
  const h = harness(t, options => options.body ? new Promise(done => {resolve = done;}) : settings());
  assert.equal(workspaceViewPath(path, 'pi'), path);
  assert.equal(h.node('form').hidden, true);
  await h.open();
  await h.reminder.refresh();
  assert.equal(h.node('enabled').checked, false);
  assert.equal(h.node('allowed').checked, false);
  assert.equal(h.node('save').disabled, true);
  assert.equal(h.node('time').value, '17:30');
  assert.equal(h.node('telegram').value, '');
  h.edit('enabled', true);
  assert.equal(h.node('allowed').checked, false);
  assert.equal(h.node('save').disabled, true);
  await h.submit();
  assert.equal(h.calls.length, 2);
  assert.ok(h.calls.every(call => !call.method && !call.body));
  h.edit('allowed', true);
  h.edit('time', '20:08');
  h.edit('telegram', 'paired');
  await h.reminder.refresh();
  assert.equal(h.calls.length, 2);
  const pending = h.submit();
  await h.submit();
  await h.reminder.refresh();
  assert.equal(h.calls.length, 3);
  const post = h.calls.at(-1);
  assert.equal(post.method, 'POST');
  assert.equal(post.csrf, true);
  assert.deepEqual(post.body, {enabled:true, backgroundAllowed:true, time:'20:08', workspace:true,
    telegramEndpointId:'paired', expectedVersion:0});
  resolve(active({time:'20:08', telegramEndpointId:'paired', telegramAvailable:true,
    nextRunAt:'2026-12-13T12:08:00Z', lastRunAt:'2026-12-12T12:08:00Z',
    lastCheckedAt:'2026-12-12T12:09:00Z', lastStatus:'published', telegramStatus:'unknown'}));
  await pending;
  assert.match(h.node('summary').textContent, /每天 20:08.*北京时间.*发送结果未知/);
  assert.match(h.node('runs').textContent, /下次核验.*20:08.*最近核验.*20:09.*已生成提醒.*结果未知/);
  assert.doesNotMatch(h.node('runs').textContent, /已发送|漏填/);
  assert.equal(h.node('save').disabled, true);
});

test('require a valid minute, at least one channel, and a currently listed personal chat', async t => {
  const h = harness(t, ({body}) => body ? active({...body, telegramAvailable:true}) : settings());
  await h.open();
  h.edit('enabled', true);
  h.edit('allowed', true);
  for (const invalid of ['', '24:00', '10:60', '09:30:05']) {
    h.edit('time', invalid);
    await h.submit();
    assert.equal(h.document.activeElement, h.node('time'));
  }
  h.edit('time', '00:00');
  h.edit('workspace', false);
  await h.submit();
  assert.match(h.node('status').textContent, /至少选择/);
  h.edit('telegram', 'not-mine');
  await h.submit();
  assert.equal(h.calls.length, 1);
  assert.equal(h.document.activeElement, h.node('telegram'));
  h.edit('telegram', 'paired');
  await h.submit();
  assert.deepEqual(h.calls.at(-1).body, {enabled:true, backgroundAllowed:true, workspace:false,
    time:'00:00', telegramEndpointId:'paired', expectedVersion:0});
});

test('an unavailable chat is never replaced, even if a new binding has the same display label', async t => {
  const remote = active({backgroundAllowed:false, nextRunAt:null, lastStatus:'endpoint_unavailable',
    telegramEndpointId:'previous', telegramAvailable:false});
  const h = harness(t, ({body}) => body ? active({version:4, telegramEndpointId:'paired', telegramAvailable:true}) : remote);
  await h.open();
  assert.match(h.node('summary').textContent, /已暂停/);
  assert.match(h.node('telegram-note').textContent, /原私聊已不可用/);
  assert.notEqual(h.node('telegram').value, 'paired');
  assert.equal(h.node('allowed').checked, false);
  h.edit('allowed', true);
  await h.submit();
  assert.equal(h.calls.length, 1);
  h.edit('telegram', 'paired');
  await h.submit();
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls.at(-1).body.telegramEndpointId, 'paired');
  assert.equal(h.node('telegram-note').hidden, true);
});

test('an expired authorization can be renewed explicitly without another read', async t => {
  const remote = active({backgroundAllowed:false, nextRunAt:null, lastStatus:'permission_unavailable',
    telegramOptions:[], lastCheckedAt:'2026-12-11T09:34:00Z'});
  const h = harness(t, ({body}) => body ? active({version:4, telegramOptions:[]}) : remote);
  await h.open();
  assert.equal(h.node('telegram').hidden, true);
  assert.equal(h.node('telegram-note').hidden, true);
  assert.equal(h.node('enabled').checked, true);
  assert.equal(h.node('allowed').checked, false);
  assert.match(h.node('summary').textContent, /已暂停.*重新授权/);
  assert.match(h.node('runs').textContent, /最近核验.*17:34/);
  assert.doesNotMatch(h.node('runs').textContent, /下次核验/);
  assert.equal(h.node('telegram').disabled, true);
  h.edit('allowed', true);
  await h.submit();
  assert.deepEqual(h.calls.at(-1).body, {enabled:true, backgroundAllowed:true, time:'17:30',
    workspace:true, telegramEndpointId:null, expectedVersion:3});
  assert.match(h.node('summary').textContent, /每天/);
  assert.equal(h.calls.length, 2);
});

for (const disable of ['enabled', 'allowed']) {
  test('unchecking ' + disable + ' stops and revokes even with stale settings', async t => {
    const revoked = disable === 'enabled';
    const remote = active({canConfigure:!revoked, backgroundAllowed:!revoked, workspace:false, time:'21:30',
      telegramEndpointId:'previous', telegramAvailable:!revoked, telegramOptions:revoked ? [] : [{id:'previous',label:'本人私聊'}]});
    const h = harness(t, ({body}) => body ? settings({version:4, canConfigure:!revoked}) : remote);
    await h.open();
    if (revoked) {
      assert.equal(h.node('time').disabled, true);
      assert.equal(h.node('telegram').disabled, true);
    } else h.edit('time', '');
    h.edit(disable, false);
    assert.equal(h.node('enabled').checked, false);
    assert.equal(h.node('allowed').checked, false);
    assert.match(h.node('save').textContent, /撤销授权/);
    await h.submit();
    assert.deepEqual(h.calls.at(-1).body, {enabled:false, backgroundAllowed:false, time:'21:30',
      workspace:false, telegramEndpointId:'previous', expectedVersion:3});
    assert.equal(h.node('time').value, '17:30');
    assert.equal(h.node('telegram').value, '');
    assert.match(h.node('status').textContent, /已关闭.*撤销/);
  });
}

test('show check and delivery outcomes without treating failed checks as missing logs', async t => {
  let remote;
  const h = harness(t, () => remote);
  for (const [lastStatus, telegramStatus, message, delivery] of [
    ['recorded',null,/已有工作日志/,null],
    ['incomplete',null,/未取全/,null],
    ['failed',null,/核验失败/,null],
    ['published','sent',/已生成提醒/,/已发送/],
    ['published','pending',/已生成提醒/,/待发送/],
    ['published','failed',/已生成提醒/,/发送失败/],
    ['published','canceled',/已生成提醒/,/已取消/],
  ]) {
    remote = active({lastStatus, telegramStatus});
    if (!h.calls.length) await h.open(); else await h.reminder.refresh();
    const run = h.node('runs').textContent;
    assert.match(run, message);
    if (delivery) assert.match(run, delivery);
    else assert.doesNotMatch(run, /未查到|漏填|已发送/);
  }
  remote = active({backgroundAllowed:false,nextRunAt:null,lastStatus:'session_unavailable'});
  await h.reminder.refresh();
  assert.match(h.node('summary').textContent, /已暂停.*泰华登录/);
  assert.match(h.node('status').textContent, /重新登录/);
  assert.ok(h.calls.every(call => !call.method));
});

test('a lost response or a changed version clears consent and requires rereading, never resubmission', async t => {
  let failure = {status:409, code:'REMINDER_VERSION'};
  const h = harness(t, ({body}) => { if (body) throw failure; return settings({version:9}); });
  await h.open();
  for (const [error, message] of [[failure,/变化/], [{status:409,code:'REMINDER_SESSION'},/泰华登录/],
    [{status:409,code:'REMINDER_TELEGRAM'},/私聊/], [new Error('private details'),/未确认/]]) {
    failure = error;
    h.edit('enabled', true);
    h.edit('allowed', true);
    await h.submit();
    assert.match(h.node('status').textContent, message);
    assert.doesNotMatch(h.node('status').textContent, /private/);
    assert.equal(h.node('form').hidden, true);
    assert.equal(h.node('allowed').checked, false);
    assert.equal(h.node('reload').hidden, false);
    await h.submit();
    await h.reload();
    assert.equal(h.calls.at(-1).method, undefined);
    assert.equal(h.node('allowed').checked, false);
  }
  assert.equal(h.calls.filter(call => call.method).length, 4);
});

test('leaving the account clears private options and discards late saves', async t => {
  let remote = settings(), resolve;
  const h = harness(t, ({body}) => body ? new Promise(done => {resolve = done;}) : remote);
  await h.open();
  h.edit('enabled', true);
  h.edit('allowed', true);
  const pending = h.submit();
  h.replaceAccount();
  assert.equal(h.node('telegram').children.length, 0);
  remote = settings({canConfigure:false, telegramOptions:[]});
  await h.open();
  resolve(active());
  await pending;
  assert.equal(h.node('form').hidden, true);
  assert.match(h.node('status').textContent, /缺少/);
  assert.equal(h.node('telegram').children.length, 1);
  assert.equal(h.node('allowed').checked, false);
});

test('a stale success response never confirms a save or retains a previous choice', async t => {
  const h = harness(t, () => settings({version:4}));
  await h.open();
  h.edit('enabled', true);
  h.edit('allowed', true);
  await h.submit();
  assert.match(h.node('summary').textContent, /待确认/);
  assert.equal(h.node('allowed').checked, false);
  assert.equal(h.node('telegram').children.length, 0);
  await h.reminder.refresh();
  assert.equal(h.calls.filter(call => call.method).length, 1);
  assert.match(h.node('summary').textContent, /已关闭/);
});

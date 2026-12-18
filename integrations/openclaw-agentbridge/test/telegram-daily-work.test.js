import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { referenceFixture } from './support/reference-reply-fixture.mjs';
import { dailyUnavailable, dailyWorkMessage } from '../lib/telegram-daily-work.js';
import { HOST_CONTEXT_META_KEY } from '../lib/host-contract.js';

const summary = '帮我总结今天的工作，看看还有哪些没写进日志。';
const draft = '日志草稿 123abb456def A1、A22';
const page = '工作汇总 123abb456def 第2页';
const answer = { state: 'daily_work', text: '工作汇总\nA1 资料 <校验> & 归档' };
const resolveName = 'agentbridge_host_daily_work';

function fixture(t) {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'oc-daily-work-'));
  const h = referenceFixture(dir);
  t.after(() => { h.close(); rmSync(dir, { recursive: true, force: true }); });
  h.extraTool = async name => name === resolveName ? answer : null;
  h.run = (text = summary, id = '72', extra = {}) => { h.receive(id, text, extra); return h.ask(text); };
  return h;
}

test('daily work grammar covers dated personal requests, explicit selection and paging only', () => {
  for (const text of [summary, page, draft, '昨日工作汇总', '今日工作日志草稿', '2026-12-16 工作汇总', '请汇总今天的工作',
    '请查看我的昨天的工作总结', '日志草稿 123abb456def A1，A2 A3', '2024-02-29工作汇总']) {
    assert.equal(dailyWorkMessage(text), true, text);
  }
  for (const text of ['今日工作汇总并提交', '同事的今日工作汇总', '2026-02-29工作汇总', '2025-13-03工作汇总', '日志草稿',
    '工作汇总 123abb456def 第0页', draft + '提交', '日志草稿 123abb456def A0', '日志草稿 123abb456def L1',
    draft + ',A1'.repeat(19), '/今日工作汇总', '本周工作汇总', '今天\n工作汇总', '']) {
    assert.equal(dailyWorkMessage(text), false, text);
  }
});

test('daily summary, page and preview return only central text on the same private message, once', async t => {
  const h = fixture(t);
  const real = h.client.callTool;
  let count = 0;
  h.client.callTool = async (name, args, options) => {
    assert.ok(options.meta[HOST_CONTEXT_META_KEY].hostInstanceId);
    count++;
    return real(name, args, options);
  };
  for (const [i, text] of [summary, page, draft].entries()) {
    const id = String(71 + i);
    assert.equal((await h.run(text, id)).queuedFinal, true);
    assert.deepEqual(h.calls.at(-1), { name: resolveName,
      args: { agent_host: 'openclaw', endpoint_key: h.binding.key, daily_work_request: text } });
    assert.equal(h.sends.at(-1).replyToId, id);
    assert.deepEqual(h.sends.at(-1).payload, { text: '工作汇总\nA1 资料 &lt;校验&gt; &amp; 归档' });
    assert.equal(h.projections.at(-1).text, answer.text);
    assert.equal(h.projections.at(-1).originalMessageId, Number(id));
  }
  h.restart();
  await h.run(draft, '73');
  assert.equal(count, 3);
  assert.equal(h.sends.length, 3);
  assert.ok(h.referenceStore.entries().every(row => row.value.kind === 'telegram-daily-work-v1'));
});

test('unverified content, stale route or non-plain input cannot produce a private daily result', async t => {
  const h = fixture(t);
  for (const extra of [{ replyToId: '12' }, { mediaPaths: ['file'] }, { metadata: { isForwarded: true } }, { isGroup: true }]) {
    assert.equal(await h.run(summary, '81', extra), undefined);
  }
  assert.equal(h.calls.length, 0);
  for (const [index, value] of [{ status: 'ordinary', text: 'not a reply' }, { ...answer, text: 'x'.repeat(3001) },
    { ...answer, text: '/flow/input/synthetic' }, null].entries()) {
    h.extraTool = async () => value;
    assert.equal((await h.run(summary, String(90 + index))).queuedFinal, true);
    assert.deepEqual(h.sends.at(-1).payload, { text: dailyUnavailable });
  }
  h.extraTool = async () => { h.token = 'changed'; return answer; };
  assert.equal((await h.run(draft, '98')).queuedFinal, false);
  assert.equal(h.sends.length, 4);
});

test('only the explicit review command can present the verified daily work card', async t => {
  const h = fixture(t);
  const card = h.card(1, 'business_input');
  Object.assign(card.presentation, { individualized: true, presentationId: 'synthetic-daily',
    url: 'https://cards.example.test/flow/input/synthetic-original/present/synthetic-daily' });
  const prepared = { state: 'waiting', status: 'waiting', taskId: h.taskId, endpointId: h.endpoint.endpointId,
    interactionId: card.interactionId, lookupOnly: false };
  const snapshot = { status: 'succeeded', endpoint: structuredClone(h.endpoint), interaction: card,
    task: { ...h.task, status: 'waiting_user', currentInteractionId: card.interactionId } };
  h.extraTool = async name => name === resolveName ? prepared :
    name === 'agentbridge_host_task_snapshot' ? snapshot : null;
  assert.equal((await h.run(draft, '80')).queuedFinal, true);
  assert.equal(h.sends.at(-1).text, dailyUnavailable);
  assert.equal(h.calls.length, 1);
  const command = draft.replace('日志草稿', '核对填写卡');
  assert.equal((await h.run(command, '81')).queuedFinal, true);
  assert.equal(h.sends.at(-1).text, '请核对工作日志填写卡，尚未提交。');
  assert.equal(h.sends.at(-1).payload.channelData.telegram.buttons[0].webApp.url, card.presentation.url);
  assert.equal(h.projections.at(-1).taskId, h.taskId);
  assert.doesNotMatch(JSON.stringify([h.referenceStore.entries(), h.projections, h.rows()]), /synthetic-daily|\/input\//);
  await h.run(command, '81');
  assert.equal(h.sends.length, 2);
  assert.equal(h.calls.length, 3);
  snapshot.task.currentInteractionId = 'changed';
  assert.equal((await h.run(command, '82')).queuedFinal, true);
  assert.deepEqual(h.sends.at(-1).payload, { text: dailyUnavailable });
});

test('message_tool_only daily command cannot call Central twice after a lost delivery receipt', async t => {
  const h = fixture(t);
  h.sendBehavior = async () => { throw Error('lost receipt'); };
  const run = async () => {
    h.receive('121', summary);
    return h.hooks.reply_dispatch({
      sessionKey: h.sessionKey, sendPolicy: 'allow', sourceReplyDeliveryMode: 'message_tool_only',
      suppressUserDelivery: true, ctx: { SessionKey: h.sessionKey, MessageSid: '121', BodyForCommands: summary,
        RawBody: summary, From: 'telegram:1001', SenderId: '1001', AccountId: 'default', ChatType: 'direct',
        Provider: 'telegram', OriginatingChannel: 'telegram', To: '1001', ChatId: '1001', OriginatingTo: '1001' },
    }, {});
  };
  assert.equal((await run()).queuedFinal, false);
  h.restart();
  assert.equal((await run()).queuedFinal, false);
  assert.equal(h.sends.length, 1);
  assert.equal(h.calls.length, 1);
  assert.equal(h.projections.length, 0);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { referenceFixture } from './support/reference-reply-fixture.mjs';
import { HOST_CONTEXT_META_KEY } from '../lib/host-contract.js';
import { unavailable } from '../lib/telegram-work-log.js';

const fill = '把我在 2026 年 8 月 30 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。';
const reopen = '请找回我的 2026 年 8 月 30 日工作日志填写卡。';
const resume = '继续我在 2026 年 8 月 30 日那次工作日志填报，带我回到原来的待填写卡，不新建、不提交。';
const status = '我这边等超时了，请核对 2026 年 8 月 30 日那张工作日志原卡是否还在等我填写。只查原任务状态，不重做，不提交。';
const resolveName = 'agentbridge_host_task_continuation_resolve';
const snapshotName = 'agentbridge_host_task_snapshot';
function fixture(t) {
  const home = mkdtempSync(path.join(os.tmpdir(), 'oc-work-log-'));
  const h = referenceFixture(home);
  t.after(() => { h.close(); rmSync(home, { recursive: true, force: true }); });
  const card = h.card(1, 'business_input');
  Object.assign(card.presentation, { individualized: true, presentationId: 'synthetic-reopen',
    url: 'https://cards.example.test/flow/input/synthetic-original/present/synthetic-reopen' });
  h.decision = { status: 'waiting', taskId: h.taskId, endpointId: h.endpoint.endpointId, interactionId: card.interactionId,
    lookupOnly: false };
  h.snapshot = { status: 'succeeded', endpoint: structuredClone(h.endpoint), interaction: card,
    task: { ...h.task, status: 'waiting_user', currentInteractionId: card.interactionId } };
  h.options = [];
  const call = h.client.callTool;
  h.client.callTool = async (name, args, options) => { h.options.push(options); return call(name, args, options); };
  h.extraTool = async name => {
    if (name === resolveName) return h.decision;
    if (name === snapshotName) return h.snapshot;
  };
  h.run = async (text = reopen, id = '71', extra = {}) => { h.receive(id, text, extra); return h.ask(text); };
  return h;
}

for (const [intent, text] of Object.entries({ fill, reopen, resume })) {
  test('work log ' + intent + ' re-presents only the original pending card, once, with a public receipt', async t => {
    const h = fixture(t);
    assert.equal((await h.run(text)).queuedFinal, true);
    const scope = { agent_host: 'openclaw', endpoint_key: h.binding.key };
    assert.deepEqual(h.calls, [
      { name: resolveName, args: { ...scope, work_log_request: text } },
      { name: snapshotName, args: { ...scope, task_id: h.taskId, event_limit: 1, artifact_limit: 1 } },
    ]);
    for (const option of h.options) assert.ok(option.meta[HOST_CONTEXT_META_KEY].hostInstanceId);
    assert.equal(h.sends[0].payload.channelData.telegram.buttons[0].webApp.url, h.snapshot.interaction.presentation.url);
    assert.equal(h.sends[0].replyToId, '71');
    assert.equal(h.projections[0].taskId, h.taskId);
    assert.equal(h.projections[0].originalMessageId, 71);
    assert.equal(h.referenceStore.entries()[0].value.kind, 'telegram-work-log-recovery-v1');
    assert.doesNotMatch(JSON.stringify([h.sends[0].text, h.referenceStore.entries(), h.projections, h.rows()]), /synthetic-reopen|\/input\//);
    h.restart();
    await h.run(text);
    assert.equal(h.sends.length, 1); assert.equal(h.calls.length, 2);
  });
}

test('status-only request never fetches or opens the form, even for a bad lookupOnly flag', async t => {
  const h = fixture(t);
  h.decision.lookupOnly = true;
  assert.equal((await h.run(status)).queuedFinal, true);
  assert.equal(h.sends[0].text, '原工作日志填写卡仍在等待本人填写，本次没有新建或提交。');
  h.decision.lookupOnly = false;
  await h.run(status, '72');
  assert.equal(h.sends[1].text, unavailable);
  assert.deepEqual(h.calls.map(call => call.name), [resolveName, resolveName]);
  assert.ok(h.sends.every(send => !send.payload.channelData));
});

test('only new fill and ordinary use the original path, read failures never do', async t => {
  const h = fixture(t);
  h.decision = { status: 'new' }; assert.equal(await h.run(fill), undefined);
  h.decision = { status: 'ordinary' }; assert.equal(await h.run(reopen, '72'), undefined);
  const stopped = ['ambiguous', 'unknown', 'changed', 'expired', 'not_found', 'unavailable', 'new', 'unrecognized'];
  for (const [index, status] of stopped.entries()) {
    h.decision = { status };
    assert.equal((await h.run(reopen, String(80 + index))).queuedFinal, true);
  }
  h.extraTool = async () => { throw Error('synthetic failure'); };
  assert.equal((await h.run(fill, '90')).queuedFinal, true);
  assert.equal(h.sends.length, stopped.length + 1);
  assert.ok(h.calls.every(call => call.name === resolveName));
  assert.ok(h.sends.every(send => !send.payload.channelData && send.text.includes('本次没有新建或提交')));
});

test('wrong or stale endpoint, task, interaction and presentation fail closed', async t => {
  const h = fixture(t);
  const original = structuredClone(h.snapshot);
  const changes = [
    x => x.endpoint.state = 'inactive', x => x.endpoint.externalSubject = '1002',
    x => x.endpoint.route.to = '1002', x => x.endpoint.route.threadId = '77',
    x => x.endpoint.route.accountId = 'other', x => x.endpoint.conversationRef = 'another',
    x => x.task.userSubject = 'another', x => x.task.agentHost = 'pi', x => x.task.status = 'outcome_unknown',
    x => x.task.taskId = 'another', x => x.task.currentInteractionId = 'newer', x => x.task.originEndpointId = 'elsewhere',
    x => x.interaction.type = 'credential', x => x.interaction.state = 'processing',
    x => x.interaction.interactionId = 'another', x => x.interaction.taskId = 'another',
    x => x.interaction.expiresAt = '2000-01-01T00:00:00Z', x => x.interaction.presentation.endpointId = 'another',
    x => x.interaction.presentation.url = 'https://elsewhere.test/input/other/present/synthetic-reopen',
    x => x.interaction.presentation.presentationId = 'other', x => x.interaction.presentation.individualized = false,
    x => x.interaction.presentation.url = 'https://cards.example.test/auth/other',
  ];
  for (const [index, change] of changes.entries()) {
    h.snapshot = structuredClone(original); change(h.snapshot);
    assert.equal((await h.run(reopen, String(100 + index))).queuedFinal, true);
    assert.deepEqual(h.sends.at(-1).payload, { text: unavailable }, change.toString());
  }
  assert.equal(h.calls.length, changes.length * 2);
});

test('requires a fresh plain native message and an unchanged authenticated route', async t => {
  const h = fixture(t);
  for (const extra of [{ replyToId: '43' }, { mediaPaths: ['photo'] }, { metadata: { isForwarded: true } }]) {
    assert.equal(await h.run(reopen, '48', extra), undefined);
  }
  assert.equal(await h.run('查看 2026 年 8 月 30 日的工作日志原文。'), undefined);
  assert.equal(h.calls.length, 0);
  h.extraTool = async () => { h.token = 'changed'; return h.decision; };
  assert.equal((await h.run()).queuedFinal, false);
  assert.equal(h.calls.length, 1); assert.equal(h.sends.length, 0);
});

test('lost delivery ACK is never replayed, a stale renderer cannot send the link', async t => {
  const h = fixture(t);
  h.sendBehavior = async () => { throw Error('lost receipt'); };
  assert.equal((await h.run()).queuedFinal, false);
  h.restart();
  assert.equal((await h.run()).queuedFinal, false);
  assert.equal(h.sends.length, 1); assert.equal(h.projections.length, 0);
  h.sendBehavior = null;
  const adapter = await h.api.runtime.channel.outbound.loadAdapter('telegram');
  const render = adapter.renderPresentation;
  adapter.renderPresentation = options => { h.now = Date.parse('2100-01-01T00:00:00Z'); return render(options); };
  assert.equal((await h.run(reopen, '72')).queuedFinal, true);
  assert.deepEqual(h.sends.at(-1).payload, { text: unavailable });
});

test('cannot replace a trusted target or repeat an original card with unknown delivery', async t => {
  const h = fixture(t);
  const adapter = await h.api.runtime.channel.outbound.loadAdapter('telegram');
  const render = adapter.renderPresentation;
  adapter.renderPresentation = () => ({ channelData: { telegram: { buttons: [{ url: 'https://elsewhere.test' }] } } });
  await h.run(reopen);
  assert.deepEqual(h.sends.at(-1).payload, { text: unavailable });
  adapter.renderPresentation = render;
  const cards = h.bridge.nativeCards;
  const scope = cards.scope(h.sessionKey), { interaction } = h.snapshot;
  h.store.registerIfAbsent(cards.key(scope, interaction.interactionId), {
    kind: 'native-card-v1', ...scope, taskId: h.taskId, interactionId: interaction.interactionId, type: interaction.type,
    createdAt: h.now, card: { state: 'delivery_unknown', attempt: 1 },
  });
  assert.equal((await h.run(reopen, '72')).queuedFinal, true);
  assert.deepEqual(h.sends.at(-1).payload, { text: unavailable });
});

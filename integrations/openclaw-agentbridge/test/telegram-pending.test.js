import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { referenceFixture } from './support/reference-reply-fixture.mjs';
import { isCurrentOwnOaPendingQuery } from '../lib/pending-intent.js';

const query = '请帮我看一下我的 ＯＡ 待办事项？';
const toolName = 'oa_workflow_pending_list';
const fixture = t => {
  const home = mkdtempSync(path.join(os.tmpdir(), 'oc-pending-'));
  const h = referenceFixture(home);
  t.after(() => { h.close(); rmSync(home, { recursive: true, force: true }); });
  h.router.clientForBinding = () => h.client;
  // Match capability_runtime's operation envelope rather than the admin
  // operation detail projection: no top-level userSubject/capability/taskId.
  h.result = { protocolVersion: '0.1', status: 'succeeded', operationId: 'synthetic-op', error: null,
    nextAction: null, interaction: null, reused: false, evidenceRefs: [],
    taskObservation: { schemaVersion: 'agentbridge.task-observation.v1', taskId: h.taskId,
      operationIds: ['synthetic-op'], interactionIds: [], taskStatus: 'succeeded', taskVersion: 3 },
    result: { collection: 'pending', count: 1,
      items: [{ title: 'private-title', affair_id: 'private-id' }], coverage: { status: 'complete' } } };
  h.view = { schemaVersion: 'agentbridge.result-view.v1', sourceTaskId: h.taskId, selectionAvailable: true,
    expiresAt: new Date(h.now + 3_600_000).toISOString(), sourceExpiresAt: new Date(h.now + 60_000).toISOString(),
    presentation: { owner: 'agentbridge', endpointId: h.endpoint.endpointId, modelMustNotCollectValues: true,
      url: 'https://cards.example.test/results/' + 'b'.repeat(43) } };
  h.extraTool = async name => {
    if (name === 'agentbridge_host_task_ensure') {
      h.onEnsure?.();
      return { status: 'succeeded', task: h.task, endpoint: h.endpoint, reused: { task: Boolean(h.reused) },
        coordinatorLease: { schema: 'agentbridge.coordinator-lease.v1', version: 4, taskId: h.taskId,
          hostInstanceId: 'openclaw-gateway', agentHost: 'openclaw', state: 'active',
          expiresAt: new Date(Date.now() + 600_000).toISOString() } };
    }
    if (name === 'agentbridge_result_view') return { status: 'succeeded', resultView: h.view };
    if (name === 'oa_session_login') return { status: 'requires_user_action', interaction: h.card() };
    if (['agentbridge_host_interaction_present', 'agentbridge_host_notification_claim'].includes(name)) return undefined;
    return { status: 'succeeded' };
  };
  h.reads = [];
  h.client.callToolResult = async (name, args, options) => {
    h.reads.push({ name, args, options }); h.onRead?.();
    return { structuredContent: h.result, content: [{ type: 'text', text: JSON.stringify(h.result) }] };
  };
  h.run = async (id = '17', text = query, changes = {}) => { h.receive(id, text, changes); return h.ask(text); };
  return h;
};

test('private query uses one scoped, non-retried OA read and a checked text+card reply', async t => {
  const h = fixture(t);
  assert.equal((await h.run()).queuedFinal, true);
  assert.equal(h.reads.length, 1);
  const [{ name, args, options }] = h.reads;
  assert.equal(name, toolName);
  assert.deepEqual(Object.keys(args), ['idempotency_key']);
  assert.match(args.idempotency_key, /^telegram-pending:[a-f0-9]{64}$/);
  assert.equal(options.meta['io.agentbridge/task'].taskId, h.taskId);
  assert.equal(options.retry, undefined);
  assert.equal(h.sends.length, 1);
  assert.equal(h.sends[0].replyToId, '17');
  assert.match(h.sends[0].text, /查到 1 项/);
  assert.equal(h.sends[0].payload.channelData.telegram.buttons[0].webApp.url, h.view.presentation.url);
  assert.equal(h.projections[0].event.messageId, '501');
  assert.equal(h.projections[0].originalMessageId, 17);
  assert.equal(h.projections[0].taskId, h.taskId);
  assert.doesNotMatch(JSON.stringify([h.referenceStore.entries(), h.projections]), /private-|\/results\//);
});

test('closed text only, never intercept a reply, combined request, filter, write or attachment', async t => {
  const h = fixture(t);
  for (const text of ['我的OA待办有哪些？', '列一下当前OA待办', query]) assert.ok(isCurrentOwnOaPendingQuery(text));
  for (const text of ['查同事OA待办', '查询OA待办并全部批准', '查看今天的OA待办', '查OA待办\n附加任务', '我有待办吗']) {
    assert.equal(await h.run('45', text), undefined);
  }
  for (const extra of [{ replyToId: '43' }, { mediaPaths: ['photo'] }, { metadata: { isForwarded: true } }]) {
    assert.equal(await h.run('46', query, extra), undefined);
  }
  assert.equal(h.reads.length, 0);
  assert.equal(h.sends.length, 0);
});

test('simultaneous callbacks, restart and unknown platform send never replay the query', async t => {
  const h = fixture(t);
  h.sendBehavior = () => { throw Error('synthetic post-send uncertainty'); };
  h.receive('17', query);
  await Promise.all([h.ask(query), h.ask(query)]);
  h.restart(); await h.run();
  assert.equal(h.reads.length, 1);
  assert.equal(h.sends.length, 1);
  assert.equal(h.projections.length, 0);
  assert.equal(h.referenceStore.entries()[0].value.state, 'delivery_unknown');
});

test('missing grant, changed owner, stale endpoint and a pre-existing task cannot start a business read', async t => {
  const h = fixture(t);
  h.router.allowedToolNamesForBinding = () => new Set();
  await h.run();
  h.router.allowedToolNamesForBinding = () => new Set([toolName]);
  h.reused = true; await h.run('18');
  h.reused = false; h.endpoint.state = 'disabled'; await h.run('19');
  h.endpoint.state = 'active'; h.onEnsure = () => { h.token = 'changed'; }; await h.run('20');
  assert.equal(h.sends.length, 1, 'only the initial generic permission failure can be reported');
  assert.ok(h.sends.every(send => !send.payload.channelData && /未能确认/.test(send.text)));
  assert.equal(h.reads.length, 0);
});

test('partial, empty, wrong-owner and unknown reads do not imply full results or trigger model fallback', async t => {
  const h = fixture(t);
  h.result.result.coverage.status = 'partial';
  await h.run(); assert.match(h.sends[0].text, /尚不完整/);
  h.result.result = { collection: 'pending', count: 0, items: [], coverage: { status: 'complete' } };
  await h.run('18'); assert.match(h.sends[1].text, /没有 OA/);
  h.result.userSubject = 'other';
  await h.run('19'); assert.match(h.sends[2].text, /未能确认/);
  h.onRead = () => { throw Error('read response lost'); };
  assert.equal((await h.run('20')).handled, true);
  assert.match(h.sends[3].text, /未能确认/);
  assert.equal(h.reads.length, 4);
});

test('login is delegated once to the exact original task and credential card', async t => {
  const h = fixture(t);
  h.result = { status: 'failed', error: { code: 'LOGIN_REQUIRED' } };
  await h.run();
  assert.equal(h.calls.filter(c => c.name === 'oa_session_login').length, 1);
  assert.equal(h.rows().filter(r => r.interactionId && r.taskId === h.taskId && r.card?.state === 'sent').length, 1);
  assert.doesNotMatch(JSON.stringify(h.projections), /\/auth\//);
});

test('a delayed read cannot send after identity change or SDK policy revocation', async t => {
  const h = fixture(t);
  h.onRead = () => { h.policy = 'deny'; };
  await h.run();
  h.policy = 'allow';
  h.onRead = () => { h.token = 'rotated'; };
  await h.run('18');
  assert.equal(h.reads.length, 2);
  assert.equal(h.sends.length, 0);
  assert.equal(h.calls.filter(c => c.name === 'agentbridge_result_view').length, 0);
});

test('recover only the confirmed public projection, with original task and message', async t => {
  const h = fixture(t);
  h.project = async () => false;
  await h.run();
  h.restart(); h.project = async () => true;
  await h.observe(); await h.observe();
  assert.equal(h.sends.length, 1);
  assert.equal(h.reads.length, 1);
  assert.equal(h.projections.length, 2);
  assert.deepEqual(h.projections[1], h.projections[0]);
  assert.equal(h.projections[1].originalMessageId, 17);
  assert.equal(h.projections[1].taskId, h.taskId);
});

test('unbound, contradictory and ambiguous evidence cannot issue a result view or report a count', async t => {
  const h = fixture(t), base = h.result;
  let id = 30;
  for (const change of [
    { taskId: 'wrong' }, { userSubject: 'another' }, { capability: 'oa.workflow.sent.list' },
    { capabilityEffect: 'write' }, { operationId: 'wrong' }, { error: {code: 'UNKNOWN'} },
    { taskObservation: undefined }, { result: { ...base.result, collection: 'sent' } },
    { result: { ...base.result, count: 2 } },
    ...[{ taskId: 'wrong' }, { schemaVersion: 'other' }, { taskStatus: 'failed' }, { taskVersion: 0 },
      { operationIds: [] }, { operationIds: ['synthetic-op', 'extra'] }, { interactionIds: ['one'] }]
      .map(change => ({ taskObservation: { ...base.taskObservation, ...change } })),
  ]) {
    h.result = { ...base, ...change };
    assert.equal((await h.run(String(++id))).queuedFinal, true);
    assert.match(h.sends.at(-1).text, /未能确认/);
    assert.equal(h.sends.at(-1).payload.channelData, undefined);
  }
  assert.equal(h.calls.filter(c => c.name === 'agentbridge_result_view').length, 0);
});
